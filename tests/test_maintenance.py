"""Tests for opt-in background sync and local disk budget maintenance."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from annex_library import cli
from annex_library import config as config_module
from annex_library import http_server as http_server_module
from annex_library import maintenance as maintenance_module
from annex_library import server as server_module
from annex_library.config import (
    ENV_BUDGET_DRY_RUN,
    ENV_BUDGET_GIB,
    ENV_BUDGET_GRACE_DAYS,
    ENV_BUDGET_INTERVAL,
    ENV_BUDGET_MODE,
    ENV_BUDGET_REQUIRE_REMOTE,
    ENV_SYNC_CONTENT_REMOTE,
    ENV_SYNC_DEBOUNCE,
    ENV_SYNC_GET,
    ENV_SYNC_INTERVAL,
    ENV_SYNC_ON_WRITE,
    HttpConfig,
    MaintenanceConfig,
)
from annex_library.index import Index
from annex_library.catalog import probe_local_present
from annex_library.maintenance import (
    MaintenanceManager,
    _directory_bytes,
    run_background_sync,
    run_disk_budget,
)
from annex_library.refresh import IndexManager
from annex_library.server import status_payload
from annex_library.tools import (
    annex_lib_locate_attachments,
    annex_lib_save,
    annex_lib_search,
    annex_lib_sync,
)
from annex_library.writes import WriteError, _remote_exists
from tests.fixtures import build_fixture, clone_fixture
from tests.test_search import WILEY_ENTRY_ID

HAS_ANNEX = shutil.which("git-annex") is not None
requires_annex = pytest.mark.skipif(not HAS_ANNEX, reason="git-annex is not installed")

REPO = Path(__file__).resolve().parents[1]

_MAINTENANCE_ENV = (
    ENV_SYNC_INTERVAL,
    ENV_SYNC_ON_WRITE,
    ENV_SYNC_DEBOUNCE,
    ENV_SYNC_CONTENT_REMOTE,
    ENV_SYNC_GET,
    ENV_BUDGET_GIB,
    ENV_BUDGET_INTERVAL,
    ENV_BUDGET_MODE,
    ENV_BUDGET_GRACE_DAYS,
    ENV_BUDGET_REQUIRE_REMOTE,
    ENV_BUDGET_DRY_RUN,
)


@pytest.fixture(autouse=True)
def _clear_maintenance_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _MAINTENANCE_ENV:
        monkeypatch.delenv(name, raising=False)


def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_AUTHOR_NAME", "maintenance-test")
    full_env.setdefault("GIT_AUTHOR_EMAIL", "maintenance-test@example.test")
    full_env.setdefault("GIT_COMMITTER_NAME", "maintenance-test")
    full_env.setdefault("GIT_COMMITTER_EMAIL", "maintenance-test@example.test")
    if env:
        full_env.update(env)
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=full_env,
    )
    if check and result.returncode:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}:\n{result.stdout}\n{result.stderr}"
        )
    return result


def _git_out(cwd: Path, *args: str, check: bool = True) -> str:
    return _git(cwd, *args, check=check).stdout.strip()


def _configure_identity(root: Path) -> None:
    _git(root, "config", "user.name", "maintenance-test")
    _git(root, "config", "user.email", "maintenance-test@example.test")


def _metadata(title: str, url: str, *, entry_id: str | None = None) -> dict:
    metadata = {
        "collection": "Misc",
        "title": title,
        "body": f"# {title}\n",
        "source": "maintenance-test",
        "url": url,
        "published": "2026-12-09",
        "captured": "2026-12-09",
        "tags": ["maintenance"],
    }
    if entry_id is not None:
        metadata["id"] = entry_id
    return metadata


def _make_manager(tmp_path: Path, root: Path, name: str, **kwargs) -> IndexManager:
    manager = IndexManager(
        Index(tmp_path / f"{name}.sqlite3", root), watch=False, **kwargs
    )
    manager.start()
    return manager


def _bare_remote(path: Path, *, annex: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare", "-q", "--initial-branch=main")
    if annex:
        _git(path, "annex", "init", "-q")
    return path


def _plain_library(source: Path, dest: Path) -> Path:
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
    return dest


def _init_annex_repo(base: Path, name: str = "AnnexLibrary") -> Path:
    root = base / name
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "--initial-branch=main")
    _configure_identity(root)
    (root / ".gitattributes").write_text(
        "* annex.largefiles=nothing\n"
        "*.pdf annex.largefiles=anything\n"
        "*.png annex.largefiles=anything\n",
        encoding="utf-8",
    )
    shutil.copyfile(REPO / "config.example.json", root / "config.json")
    _git(root, "annex", "init", "-q")
    _git(root, "add", ".gitattributes", "config.json")
    _git(root, "commit", "-qm", "initial library")
    return root


def _annex_commit(
    root: Path, relative: str, data: bytes, timestamp: int
) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    date = f"@{timestamp} +0000"
    env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    _git(root, "annex", "add", "--", relative, env=env)
    _git(root, "commit", "-qm", f"add {relative}", env=env)
    return path


def _setup_annex_remote(root: Path, base: Path) -> Path:
    remote = _bare_remote(base / "annex-remote.git", annex=True)
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-u", "origin", "HEAD")
    _git(root, "annex", "wanted", "origin", "anything")
    _git(root, "annex", "copy", "--to", "origin", "--auto")
    _git(root, "annex", "sync", "--no-commit", "--no-content", check=False)
    return remote


def _setup_annex_fixture(tmp_path: Path, fixture_library: Path, name: str = "Lib") -> Path:
    root = clone_fixture(fixture_library, tmp_path / name)
    _configure_identity(root)
    return root


# --------------------------------------------------------------------------- #
# 1. MaintenanceConfig parsing and validation
# --------------------------------------------------------------------------- #


def test_maintenance_config_defaults_and_properties() -> None:
    config = MaintenanceConfig.from_env()
    assert config.sync_interval is None
    assert config.sync_on_write is False
    assert config.sync_debounce == 3.0
    assert config.sync_content_remote is None
    assert config.sync_get is False
    assert config.budget_gib is None
    assert config.budget_interval == 900.0
    assert config.budget_mode == "disk"
    assert config.budget_grace_days == 14.0
    assert config.budget_require_remote is None
    assert config.budget_dry_run is False
    assert config.sync_enabled is False
    assert config.budget_enabled is False
    assert config.enabled is False
    assert config.effective_budget_remote is None

    sync_only = MaintenanceConfig(sync_interval=60.0, sync_content_remote="cos")
    assert sync_only.sync_enabled is True
    assert sync_only.budget_enabled is False
    assert sync_only.enabled is True
    assert sync_only.effective_budget_remote == "cos"

    both = MaintenanceConfig(
        sync_interval=60.0,
        sync_content_remote="cos",
        budget_gib=1.5,
        budget_require_remote="s3",
    )
    assert both.enabled is True
    assert both.budget_enabled is True
    assert both.effective_budget_remote == "s3"

    assert MaintenanceConfig.from_env(sync_interval=0).sync_interval is None
    assert MaintenanceConfig.from_env(budget_gib=0).budget_gib is None
    assert MaintenanceConfig(sync_interval=-1).sync_interval == -1
    with pytest.raises(ValueError):
        MaintenanceConfig(sync_interval=-1).check()


def test_maintenance_config_env_parsing_and_cli_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_SYNC_INTERVAL, "120.5")
    monkeypatch.setenv(ENV_SYNC_ON_WRITE, "1")
    monkeypatch.setenv(ENV_SYNC_DEBOUNCE, "0.25")
    monkeypatch.setenv(ENV_SYNC_CONTENT_REMOTE, "cos")
    monkeypatch.setenv(ENV_SYNC_GET, "true")
    monkeypatch.setenv(ENV_BUDGET_GIB, "2.5")
    monkeypatch.setenv(ENV_BUDGET_INTERVAL, "45")
    monkeypatch.setenv(ENV_BUDGET_MODE, "content")
    monkeypatch.setenv(ENV_BUDGET_GRACE_DAYS, "7")
    monkeypatch.setenv(ENV_BUDGET_REQUIRE_REMOTE, "origin")
    monkeypatch.setenv(ENV_BUDGET_DRY_RUN, "yes")
    config = MaintenanceConfig.from_env()
    assert config.sync_interval == 120.5
    assert config.sync_on_write is True
    assert config.sync_debounce == 0.25
    assert config.sync_content_remote == "cos"
    assert config.sync_get is True
    assert config.budget_gib == 2.5
    assert config.budget_interval == 45.0
    assert config.budget_mode == "content"
    assert config.budget_grace_days == 7.0
    assert config.budget_require_remote == "origin"
    assert config.budget_dry_run is True

    override = MaintenanceConfig.from_env(
        sync_interval=0,
        sync_content_remote="other",
        budget_gib=0,
        budget_dry_run=False,
    )
    assert override.sync_interval is None
    assert override.sync_content_remote == "other"
    assert override.budget_gib is None
    assert override.budget_dry_run is False


def test_maintenance_config_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for kwargs in (
        {"sync_interval": -1},
        {"sync_interval": float("inf")},
        {"sync_interval": float("nan")},
        {"sync_debounce": -0.5},
        {"sync_debounce": float("nan")},
        {"budget_gib": -0.1},
        {"budget_interval": 0},
        {"budget_interval": -1},
        {"budget_grace_days": -1},
        {"budget_mode": "bogus"},
        {"sync_content_remote": ""},
        {"sync_content_remote": "-bad"},
        {"sync_content_remote": "bad remote"},
        {"budget_require_remote": "bad\tremote"},
        {"budget_require_remote": "bad\nremote"},
    ):
        with pytest.raises(ValueError):
            MaintenanceConfig.from_env(**kwargs)

    for name, value in (
        (ENV_SYNC_INTERVAL, "-1"),
        (ENV_SYNC_INTERVAL, "not-a-number"),
        (ENV_SYNC_ON_WRITE, "sometimes"),
        (ENV_SYNC_DEBOUNCE, "-1"),
        (ENV_SYNC_CONTENT_REMOTE, "-bad"),
        (ENV_SYNC_CONTENT_REMOTE, "bad remote"),
        (ENV_BUDGET_GIB, "-0.5"),
        (ENV_BUDGET_INTERVAL, "0"),
        (ENV_BUDGET_MODE, "invalid"),
        (ENV_BUDGET_GRACE_DAYS, "-2"),
        (ENV_BUDGET_REQUIRE_REMOTE, "bad remote"),
        (ENV_BUDGET_DRY_RUN, "maybe"),
    ):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError):
            MaintenanceConfig.from_env()
        monkeypatch.delenv(name, raising=False)


def test_server_cli_flags_parse_into_maintenance_config(
    monkeypatch: pytest.MonkeyPatch,
    fixture_library: Path,
    tmp_path: Path,
) -> None:
    parsed = server_module._parse_args(
        [
            "--sync-interval",
            "60",
            "--sync-on-write",
            "--sync-debounce",
            "1.5",
            "--sync-content-remote",
            "cos",
            "--sync-get",
            "--budget-gib",
            "2.5",
            "--budget-interval",
            "30",
            "--budget-mode",
            "content",
            "--budget-grace-days",
            "7",
            "--budget-require-remote",
            "s3",
            "--budget-dry-run",
        ]
    )
    assert parsed.sync_interval == 60.0
    assert parsed.sync_on_write is True
    assert parsed.sync_debounce == 1.5
    assert parsed.sync_content_remote == "cos"
    assert parsed.sync_get is True
    assert parsed.budget_gib == 2.5
    assert parsed.budget_interval == 30.0
    assert parsed.budget_mode == "content"
    assert parsed.budget_grace_days == 7.0
    assert parsed.budget_require_remote == "s3"
    assert parsed.budget_dry_run is True

    captured: list[MaintenanceConfig] = []

    def fake_http(server, manager, config, maintenance_config) -> None:
        captured.append(maintenance_config)

    monkeypatch.setattr(http_server_module, "run_http_server", fake_http)
    monkeypatch.setattr(server_module, "build_server", lambda manager: object())
    code = server_module.main(
        [
            "--transport",
            "http",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "http.sqlite3"),
            "--sync-interval",
            "60",
            "--sync-on-write",
            "--budget-gib",
            "1",
            "--budget-dry-run",
        ]
    )
    assert code == 0
    assert len(captured) == 1
    config = captured[0]
    assert config.sync_interval == 60.0
    assert config.sync_on_write is True
    assert config.budget_gib == 1.0
    assert config.budget_dry_run is True


def test_server_main_exits_2_for_invalid_maintenance_env(
    monkeypatch: pytest.MonkeyPatch,
    fixture_library: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(ENV_SYNC_INTERVAL, "-5")
    code = server_module.main(
        [
            "--transport",
            "http",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "index.sqlite3"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert "error:" in captured.err
    assert "Traceback" not in captured.err


def test_server_main_stdio_does_not_start_maintenance(
    monkeypatch: pytest.MonkeyPatch,
    fixture_library: Path,
    tmp_path: Path,
) -> None:
    started = {"called": False}

    def fail_start(self) -> None:
        started["called"] = True
        raise AssertionError("maintenance must not start in stdio mode")

    stdio_calls: list[str] = []

    class FakeStdioServer:
        async def run_stdio_async(self) -> None:
            stdio_calls.append("stdio")

    monkeypatch.setattr(MaintenanceManager, "start", fail_start)
    monkeypatch.setattr(server_module, "build_server", lambda manager: FakeStdioServer())
    monkeypatch.setenv(ENV_SYNC_INTERVAL, "1")
    monkeypatch.setenv(ENV_BUDGET_GIB, "0.001")
    code = server_module.main(
        [
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "stdio.sqlite3"),
            "--no-watch",
        ]
    )
    assert code == 0
    assert stdio_calls == ["stdio"]
    assert started["called"] is False


def test_annex_lib_cli_status_has_no_maintenance(
    monkeypatch: pytest.MonkeyPatch,
    fixture_library: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(ENV_SYNC_INTERVAL, "1")
    monkeypatch.setenv(ENV_BUDGET_GIB, "0.001")
    code = cli.main(
        [
            "status",
            "--library",
            str(fixture_library),
            "--index",
            str(tmp_path / "cli.sqlite3"),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert "maintenance" not in payload


# --------------------------------------------------------------------------- #
# 2. Shared helpers and pure-Python directory size
# --------------------------------------------------------------------------- #


def test_directory_bytes_counts_files_and_deduplicates_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "objects"
    assert _directory_bytes(root) == 0
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "one.bin").write_bytes(b"x" * 100)
    (root / "a" / "b" / "two.bin").write_bytes(b"y" * 250)
    assert _directory_bytes(root) == 350
    os.link(root / "a" / "one.bin", root / "a" / "b" / "one-link.bin")
    assert _directory_bytes(root) == 350
    os.symlink(root / "a" / "one.bin", root / "a" / "link")
    assert _directory_bytes(root) == 350


def test_remote_exists_recognizes_standard_and_special_remotes(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "Remotes")
    remote = _bare_remote(tmp_path / "remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    assert _remote_exists(root, "origin") is True
    _git(root, "config", "remote.cos.annex-uuid", "11111111-2222-3333-4444-555555555555")
    assert _remote_exists(root, "cos") is True
    assert _remote_exists(root, "missing") is False
    # An annex remote can exist without a fetch URL.
    assert _git(root, "config", "--get", "remote.cos.url", check=False).returncode != 0


# --------------------------------------------------------------------------- #
# 3. Background sync
# --------------------------------------------------------------------------- #


def test_background_sync_no_remotes_skips(fixture_library: Path, tmp_path: Path) -> None:
    root = clone_fixture(fixture_library, tmp_path / "NoRemote")
    manager = _make_manager(tmp_path, root, "no-remote")
    try:
        assert run_background_sync(
            manager, MaintenanceConfig(sync_interval=60), trigger="periodic"
        ) == {"status": "skipped", "reason": "no_remote", "trigger": "periodic"}
        assert run_background_sync(
            manager, MaintenanceConfig(sync_on_write=True), trigger="write"
        ) == {"status": "skipped", "reason": "no_remote", "trigger": "write"}
    finally:
        manager.stop()


def test_background_sync_plain_git_pulls_and_pushes(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _plain_library(fixture_library, tmp_path / "PlainLibrary")
    remote = _bare_remote(tmp_path / "plain-remote.git")
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-u", "origin", "HEAD")
    manager = _make_manager(tmp_path, root, "plain-sync")
    try:
        saved = annex_lib_save(
            manager,
            metadata=_metadata("Plain Sync Entry", "https://example.test/plain-sync"),
            request_id="plain-sync-1",
        )
        assert saved["status"] == "committed"
        dirty = root / "untracked-dirty.txt"
        dirty.write_text("untouched\n", encoding="utf-8")

        result = run_background_sync(
            manager, MaintenanceConfig(sync_interval=60)
        )
        assert result["status"] == "synced"
        assert result["annex"] is False
        assert result["trigger"] == "periodic"
        assert result["head_before"] == result["head_after"] == saved["commit_sha"]
        assert _git_out(remote, "rev-parse", "refs/heads/main") == saved["commit_sha"]
        assert "?? untracked-dirty.txt" in _git_out(root, "status", "--porcelain")
        assert _git_out(remote, "cat-file", "-e", "HEAD:untracked-dirty.txt", check=False) == "" or (
            _git(remote, "cat-file", "-e", "HEAD:untracked-dirty.txt", check=False).returncode != 0
        )

        clone = tmp_path / "Clone"
        _git(tmp_path, "clone", "-q", str(remote), str(clone))
        _configure_identity(clone)
        other = _make_manager(tmp_path, clone, "clone-sync")
        try:
            remote_saved = annex_lib_save(
                other,
                metadata=_metadata(
                    "Remote Sync Entry", "https://example.test/remote-sync"
                ),
                request_id="remote-sync-1",
            )
            assert remote_saved["status"] == "committed"
        finally:
            other.stop()
        _git(clone, "push", "origin", "HEAD")

        pulled = run_background_sync(manager, MaintenanceConfig(sync_interval=60))
        assert pulled["status"] == "synced"
        assert pulled["updated"] is True
        assert pulled["head_before"] == saved["commit_sha"]
        assert pulled["head_after"] == remote_saved["commit_sha"]
        found = annex_lib_search(manager, title="Remote Sync Entry")
        assert found["total_works"] == 1
    finally:
        manager.stop()


def test_background_sync_debounces_rapid_writes(tmp_path: Path) -> None:
    root = _init_annex_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "debounce")
    calls: list[str] = []
    fired = threading.Event()

    def fake_sync(manager, config, *, trigger="periodic"):
        calls.append(trigger)
        fired.set()
        return {"status": "synced", "trigger": trigger}

    maintenance = MaintenanceManager(
        manager,
        MaintenanceConfig(sync_on_write=True, sync_debounce=0.15),
        initial_sync_delay=0.0,
        initial_budget_delay=0.0,
        run_sync=fake_sync,
        run_budget=lambda manager, config: {"status": "disabled"},
    )
    try:
        maintenance.start()
        for _ in range(3):
            maintenance.notify_write()
            time.sleep(0.04)
        assert fired.wait(2.0), "debounced sync did not run"
        time.sleep(0.25)
        assert calls == ["write"]
    finally:
        maintenance.stop()
        manager.stop()


def test_maintenance_manager_runs_sync_before_budget_and_handles_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _init_annex_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "loop")
    events: list[str] = []
    ran_both = threading.Event()

    def fake_sync(manager, config, *, trigger="periodic"):
        events.append(f"sync:{trigger}")
        return {"status": "synced"}

    def fake_budget(manager, config):
        events.append("budget")
        if events.count("budget") >= 2:
            ran_both.set()
        return {"status": "within_budget"}

    maintenance = MaintenanceManager(
        manager,
        MaintenanceConfig(
            sync_interval=0.05, budget_gib=1.0, budget_interval=0.05
        ),
        initial_sync_delay=0.05,
        initial_budget_delay=0.05,
        run_sync=fake_sync,
        run_budget=fake_budget,
    )
    try:
        maintenance.start()
        assert ran_both.wait(2.0)
        maintenance.stop()
        assert events[:4] == ["sync:periodic", "budget", "sync:periodic", "budget"]
        description = maintenance.describe()
        assert description["sync"]["last_status"] == "synced"
        assert description["budget"]["last_status"] == "within_budget"
        assert description["sync"]["last_run_at"] is not None
        assert description["sync"]["last_duration_ms"] is not None
    finally:
        maintenance.stop()

    failing = MaintenanceManager(
        manager,
        MaintenanceConfig(sync_interval=0.03, budget_gib=1.0, budget_interval=0.03),
        initial_sync_delay=0.03,
        initial_budget_delay=0.03,
        run_sync=lambda manager, config, *, trigger="periodic": (_ for _ in ()).throw(
            RuntimeError("sync exploded")
        ),
        run_budget=lambda manager, config: (_ for _ in ()).throw(
            RuntimeError("budget exploded")
        ),
    )
    try:
        failing.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            desc = failing.describe()
            if (
                desc["sync"]["last_status"] == "error"
                and desc["budget"]["last_status"] == "error"
            ):
                break
            time.sleep(0.02)
        desc = failing.describe()
        assert desc["sync"]["last_status"] == "error"
        assert "sync exploded" in desc["sync"]["last_error"]
        assert desc["budget"]["last_status"] == "error"
        assert "budget exploded" in desc["budget"]["last_error"]
        assert failing._thread is not None and failing._thread.is_alive()
    finally:
        failing.stop()
        manager.stop()
    stderr = capsys.readouterr().err
    assert "annex-library maintenance sync failed" in stderr
    assert "annex-library maintenance budget failed" in stderr


@requires_annex
def test_annex_background_sync_copies_content_and_preserves_dirty_files(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _setup_annex_fixture(tmp_path, fixture_library)
    remote = _bare_remote(tmp_path / "remote.git", annex=True)
    _git(root, "remote", "add", "origin", str(remote))
    _git(root, "push", "-u", "origin", "HEAD")
    _git(root, "annex", "wanted", "origin", "anything")
    _git(root, "annex", "sync", "--no-commit", "--no-content")
    manager = _make_manager(tmp_path, root, "annex-sync")
    try:
        head_before = _git_out(root, "rev-parse", "HEAD")
        dirty = root / "dirty-untracked.txt"
        dirty.write_text("must stay untracked\n", encoding="utf-8")
        result = run_background_sync(
            manager,
            MaintenanceConfig(sync_interval=60, sync_content_remote="origin"),
        )
        assert result["status"] == "synced"
        assert result["annex"] is True
        assert result["content_remote"] == "origin"
        assert result["head_before"] == result["head_after"] == head_before
        assert _git_out(root, "rev-parse", "HEAD") == head_before
        keys = [
            line.split("\t", 1)[1]
            for line in _git_out(
                root, "annex", "find", "--in=here", "--format=${file}\\t${key}\\n"
            ).splitlines()
        ]
        assert keys
        remote_objects = list((remote / "annex" / "objects").rglob("*"))
        remote_names = {path.name for path in remote_objects if path.is_file()}
        assert all(key in remote_names for key in keys)
        assert dirty.read_text(encoding="utf-8") == "must stay untracked\n"
        assert "?? dirty-untracked.txt" in _git_out(root, "status", "--porcelain")
        assert _git(root, "cat-file", "-e", "HEAD:dirty-untracked.txt", check=False).returncode != 0
    finally:
        manager.stop()


@requires_annex
def test_annex_background_sync_get_fetches_wanted_content(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _setup_annex_fixture(tmp_path, fixture_library)
    _setup_annex_remote(root, tmp_path)

    clone = tmp_path / "Clone"
    _git(tmp_path, "clone", "-q", "-b", "main", str(tmp_path / "annex-remote.git"), str(clone))
    _configure_identity(clone)
    _git(clone, "annex", "init")
    _git(clone, "annex", "wanted", "here", "anything")
    assert _git_out(clone, "annex", "find", "--in=here") == ""
    manager = _make_manager(tmp_path, clone, "annex-get")
    try:
        dirty = clone / "dirty.txt"
        dirty.write_text("untouched\n", encoding="utf-8")
        result = run_background_sync(
            manager, MaintenanceConfig(sync_interval=60, sync_get=True)
        )
        assert result["status"] == "synced"
        assert result["files_fetched"] > 0
        fetched = _git_out(clone, "annex", "find", "--in=here")
        assert fetched
        sample = fetched.splitlines()[0]
        assert (clone / sample).exists()
        assert dirty.read_text(encoding="utf-8") == "untouched\n"
        assert "?? dirty.txt" in _git_out(clone, "status", "--porcelain")
    finally:
        manager.stop()


@requires_annex
def test_annex_pull_and_background_sync_keep_local_pdfs_when_wanted_excludes_pdf(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _setup_annex_fixture(tmp_path, fixture_library)
    _setup_annex_remote(root, tmp_path)
    _git(root, "annex", "wanted", "here", "exclude=*.pdf")
    pdfs = [
        line
        for line in _git_out(root, "annex", "find", "--in=here", "--format=${file}\\n").splitlines()
        if line.lower().endswith(".pdf")
    ]
    assert pdfs
    manager = _make_manager(tmp_path, root, "annex-pdf")
    try:
        assert run_background_sync(
            manager,
            MaintenanceConfig(sync_interval=60, sync_get=True),
        )["status"] == "synced"
        for pdf in pdfs:
            assert (root / pdf).exists(), pdf
        pulled = annex_lib_sync(manager, direction="pull", content=True)
        assert pulled["status"] == "synced"
        assert pulled["annex"] is True
        assert pulled["content"] is True
        for pdf in pdfs:
            assert (root / pdf).exists(), pdf
            assert probe_local_present(root / pdf), pdf
    finally:
        manager.stop()


@requires_annex
def test_annex_sync_pull_get_auto_with_explicit_remote_keeps_pdfs(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _setup_annex_fixture(tmp_path, fixture_library)
    _setup_annex_remote(root, tmp_path)
    _git(root, "annex", "wanted", "here", "exclude=*.pdf")
    pdfs = [
        line
        for line in _git_out(root, "annex", "find", "--in=here", "--format=${file}\\n").splitlines()
        if line.lower().endswith(".pdf")
    ]
    manager = _make_manager(tmp_path, root, "annex-pull-remote")
    try:
        result = annex_lib_sync(
            manager, remote="origin", direction="pull", content=True
        )
        assert result["status"] == "synced"
        for pdf in pdfs:
            assert (root / pdf).exists(), pdf
    finally:
        manager.stop()


def test_execute_write_notifies_once_for_new_commit_only(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "NotifyLib")
    manager = _make_manager(tmp_path, root, "notify")
    calls: list[str] = []

    class FakeMaintenance:
        def notify_write(self) -> None:
            calls.append("notify")

        def describe(self) -> dict:
            return {"sync": {}, "budget": {}}

    manager.attach_maintenance(FakeMaintenance())
    try:
        args = dict(
            metadata=_metadata(
                "Notify Entry",
                "https://example.test/notify",
                entry_id="20261209T000000.000000Z",
            ),
            request_id="notify-1",
        )
        saved = annex_lib_save(manager, **args)
        assert saved["status"] == "committed"
        assert calls == ["notify"]
        replay = annex_lib_save(manager, **args)
        assert replay["replayed"] is True
        assert calls == ["notify"]
        unchanged = annex_lib_save(
            manager,
            metadata=_metadata(
                "Notify Entry",
                "https://example.test/notify",
                entry_id="20261209T000000.000000Z",
            ),
            request_id="notify-2",
        )
        assert unchanged["status"] == "unchanged"
        assert calls == ["notify"]
    finally:
        manager.stop()


def test_execute_write_skips_notify_after_successful_auto_push(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _plain_library(fixture_library, tmp_path / "AutoPushLib")
    remote = _bare_remote(tmp_path / "auto-push.git")
    _git(root, "remote", "add", "origin", str(remote))
    manager = _make_manager(tmp_path, root, "auto-push-notify", auto_push=True)
    calls: list[str] = []

    class FakeMaintenance:
        def notify_write(self) -> None:
            calls.append("notify")

    manager.attach_maintenance(FakeMaintenance())
    try:
        saved = annex_lib_save(
            manager,
            metadata=_metadata("Auto Push Notify", "https://example.test/apn"),
            request_id="apn-1",
        )
        assert saved["status"] == "committed"
        assert saved["push"]["status"] == "pushed"
        assert calls == []
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# 4. Disk budget eviction
# --------------------------------------------------------------------------- #


def _budget_repo(tmp_path: Path, *, require_remote: bool = False) -> Path:
    root = _init_annex_repo(tmp_path)
    now = int(time.time())
    _annex_commit(root, "bundle/old.pdf", b"%PDF" + b"A" * 96, 1_600_000_000)
    _annex_commit(root, "bundle/mid.pdf", b"%PDF" + b"B" * 196, 1_600_000_100)
    _annex_commit(root, "bundle/new.pdf", b"%PDF" + b"C" * 46, 1_600_000_200)
    _annex_commit(root, "bundle/protected.png", b"\x89PNG" + b"P" * 146, 1_599_000_000)
    _annex_commit(root, "bundle/fresh.pdf", b"%PDF" + b"F" * 76, now)
    _setup_annex_remote(root, tmp_path)
    _annex_commit(root, "bundle/sole.pdf", b"%PDF" + b"S" * 116, 1_600_000_300)
    return root


def _tiny_budget(usage_hint: int = 100) -> float:
    return max(1, usage_hint) / (1024**3)


@requires_annex
def test_disk_budget_disabled_and_not_annex(fixture_library: Path, tmp_path: Path) -> None:
    root = _plain_library(fixture_library, tmp_path / "PlainBudget")
    manager = _make_manager(tmp_path, root, "plain-budget")
    try:
        assert run_disk_budget(manager, MaintenanceConfig()) == {"status": "disabled"}
        assert run_disk_budget(manager, MaintenanceConfig(budget_gib=1.0)) == {
            "status": "skipped",
            "reason": "not_annex",
        }
    finally:
        manager.stop()


@requires_annex
def test_disk_budget_within_budget_noop(tmp_path: Path) -> None:
    root = _budget_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "budget-within")
    try:
        usage = _directory_bytes(root / ".git" / "annex" / "objects")
        config = MaintenanceConfig(budget_gib=(usage + 100) / (1024**3))
        result = run_disk_budget(manager, config)
        assert result["status"] == "within_budget"
        assert result["dropped_files"] == 0
        assert (root / "bundle" / "old.pdf").exists()
        assert (root / "bundle" / "mid.pdf").exists()
    finally:
        manager.stop()


@requires_annex
def test_disk_budget_dry_run_plans_without_dropping(tmp_path: Path) -> None:
    root = _budget_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "budget-dry")
    try:
        config = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=0,
            budget_dry_run=True,
        )
        result = run_disk_budget(manager, config, now=time.time() + 10)
        assert result["status"] == "dry_run"
        assert result["dry_run"] is True
        assert result["planned_files"] > 0
        assert result["planned_bytes"] > 0
        assert result["dropped_files"] == 0
        assert result["dropped_bytes"] == 0
        for name in ("old.pdf", "mid.pdf", "new.pdf", "sole.pdf", "fresh.pdf", "protected.png"):
            assert (root / "bundle" / name).exists()
    finally:
        manager.stop()


@requires_annex
def test_disk_budget_skips_protected_extension_and_grace_period(
    tmp_path: Path,
) -> None:
    root = _budget_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "budget-filters")
    try:
        protected = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=0,
        )
        result = run_disk_budget(manager, protected, now=time.time() + 10)
        assert result["status"] == "dropped"
        assert result["protected_skipped"] >= 1
        assert (root / "bundle" / "protected.png").exists()

        grace = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=14.0,
        )
        # The repo now has fewer files; use a fresh repo to isolate the grace
        # filter while the fresh.pdf file is still within the grace window.
    finally:
        manager.stop()

    grace_root = _budget_repo(tmp_path / "grace")
    grace_manager = _make_manager(tmp_path, grace_root, "budget-grace")
    try:
        grace = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=14.0,
        )
        result = run_disk_budget(grace_manager, grace, now=time.time())
        assert result["status"] == "dropped"
        assert result["grace_skipped"] >= 1
        assert (grace_root / "bundle" / "fresh.pdf").exists()
        assert (grace_root / "bundle" / "protected.png").exists()
    finally:
        grace_manager.stop()


@requires_annex
def test_disk_budget_never_drops_sole_local_copy(tmp_path: Path) -> None:
    root = _budget_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "budget-sole")
    try:
        config = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=0,
        )
        result = run_disk_budget(manager, config, now=time.time() + 10)
        assert result["status"] == "dropped"
        assert (root / "bundle" / "sole.pdf").exists()
        assert "?? bundle/sole.pdf" not in _git_out(root, "status", "--porcelain")
    finally:
        manager.stop()

    # With an explicit required remote, the same local-only file is not a
    # candidate either while remote-backed files are evicted.
    require_root = _budget_repo(tmp_path / "require")
    require_manager = _make_manager(tmp_path, require_root, "budget-require")
    try:
        config = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=0,
            budget_require_remote="origin",
        )
        assert config.effective_budget_remote == "origin"
        result = run_disk_budget(require_manager, config, now=time.time() + 10)
        assert result["status"] == "dropped"
        assert (require_root / "bundle" / "sole.pdf").exists()
        assert not (require_root / "bundle" / "old.pdf").exists()
    finally:
        require_manager.stop()


@requires_annex
def test_disk_budget_evicts_oldest_first_to_95_percent(tmp_path: Path) -> None:
    root = _init_annex_repo(tmp_path)
    for index in range(5):
        _annex_commit(
            root,
            f"bundle/file-{index}.pdf",
            b"%PDF" + bytes([65 + index]) * 96,
            1_600_000_000 + index * 100,
        )
    _setup_annex_remote(root, tmp_path)
    manager = _make_manager(tmp_path, root, "budget-order")
    try:
        budget_bytes = 260
        budget_gib = budget_bytes / (1024**3)
        actual_budget = int(budget_gib * 1024**3)
        config = MaintenanceConfig(
            budget_gib=budget_gib,
            budget_grace_days=0,
        )
        # Sanity-check that all five 100-byte objects are visible.
        assert _directory_bytes(root / ".git" / "annex" / "objects") == 500
        result = run_disk_budget(manager, config, now=time.time() + 10)
        assert result["status"] == "dropped"
        assert result["budget_bytes"] == actual_budget
        soft_limit = int(actual_budget * 0.95)
        assert result["usage_bytes"] == 500
        assert result["excess_bytes"] == 500 - soft_limit
        expected_files = 3
        assert result["dropped_files"] == expected_files
        assert result["planned_files"] == expected_files
        assert not (root / "bundle" / "file-0.pdf").exists()
        assert not (root / "bundle" / "file-1.pdf").exists()
        assert not (root / "bundle" / "file-2.pdf").exists()
        for index in range(3, 5):
            assert (root / "bundle" / f"file-{index}.pdf").exists()
        remaining = _directory_bytes(root / ".git" / "annex" / "objects")
        assert remaining <= soft_limit
        assert remaining == 200
    finally:
        manager.stop()


@requires_annex
def test_disk_budget_refreshes_index_local_present(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = _setup_annex_fixture(tmp_path, fixture_library)
    _setup_annex_remote(root, tmp_path)
    manager = _make_manager(tmp_path, root, "budget-local-present")
    try:
        before = annex_lib_locate_attachments(manager, entry_id=WILEY_ENTRY_ID)
        pdf_attachments = [
            item
            for item in before["attachments"]
            if item["annex_tracked"] and item["path"].lower().endswith(".pdf")
        ]
        assert pdf_attachments
        assert all(item["local_content"] == "present" for item in pdf_attachments)

        config = MaintenanceConfig(
            budget_gib=_tiny_budget(),
            budget_grace_days=0,
        )
        result = run_disk_budget(manager, config, now=time.time() + 30 * 86400)
        assert result["status"] == "dropped"
        assert result["dropped_files"] > 0

        after = annex_lib_locate_attachments(manager, entry_id=WILEY_ENTRY_ID)
        by_path = {item["path"]: item for item in after["attachments"]}
        for item in pdf_attachments:
            assert by_path[item["path"]]["local_content"] == "missing"
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# 5. /status integration and HTTP server lifecycle
# --------------------------------------------------------------------------- #


def test_status_payload_includes_maintenance_only_when_attached(
    fixture_library: Path, tmp_path: Path
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "StatusLib")
    manager = _make_manager(tmp_path, root, "status")
    try:
        assert "maintenance" not in status_payload(manager)
        config = MaintenanceConfig(
            sync_interval=60.0,
            sync_content_remote="cos",
            budget_gib=1.0,
            budget_require_remote="origin",
            budget_mode="content",
        )
        maintenance = MaintenanceManager(
            manager,
            config,
            initial_sync_delay=1000.0,
            initial_budget_delay=1000.0,
            run_sync=lambda manager, config, *, trigger="periodic": {
                "status": "synced"
            },
            run_budget=lambda manager, config: {"status": "within_budget"},
        )
        manager.attach_maintenance(maintenance)
        payload = status_payload(manager)
        assert set(payload) == set(status_payload(manager))
        assert "maintenance" in payload
        assert set(payload["maintenance"]) == {"sync", "budget"}
        assert payload["maintenance"]["sync"]["enabled"] is True
        assert payload["maintenance"]["sync"]["interval"] == 60.0
        assert payload["maintenance"]["sync"]["content_remote"] == "cos"
        assert payload["maintenance"]["budget"]["enabled"] is True
        assert payload["maintenance"]["budget"]["budget_gib"] == 1.0
        assert payload["maintenance"]["budget"]["effective_remote"] == "origin"
        assert payload["maintenance"]["budget"]["mode"] == "content"
        for component in ("sync", "budget"):
            for key in (
                "last_run_at",
                "last_status",
                "last_error",
                "last_duration_ms",
                "last_result",
            ):
                assert key in payload["maintenance"][component]
        manager.detach_maintenance()
        assert "maintenance" not in status_payload(manager)
    finally:
        manager.stop()


def test_http_server_starts_and_stops_maintenance(
    fixture_library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "HttpMaint")
    manager = _make_manager(tmp_path, root, "http-maint")
    seen: dict = {}

    class FakeUvicornServer:
        def __init__(
            self,
            config,
            *,
            startup_warning=None,
            startup_message=None,
        ) -> None:
            seen["startup_message"] = startup_message
            seen["maintenance_obj"] = manager._maintenance

        async def serve(self) -> None:
            seen["status"] = status_payload(manager)

    monkeypatch.setattr(
        http_server_module, "_GracefulUvicornServer", FakeUvicornServer
    )
    monkeypatch.setattr(
        http_server_module, "build_http_app", lambda server, manager, config: object()
    )
    try:
        config = HttpConfig(host="127.0.0.1", port=8765)
        maintenance_config = MaintenanceConfig(
            sync_interval=60.0,
            sync_on_write=True,
            budget_gib=1.0,
        )
        asyncio.run(
            http_server_module.run_http_server_async(
                object(), manager, config, maintenance_config
            )
        )
        assert "maintenance=" in seen["startup_message"]
        assert "sync(" in seen["startup_message"]
        assert "budget(" in seen["startup_message"]
        assert "maintenance" in seen["status"]
        assert set(seen["status"]["maintenance"]) == {"sync", "budget"}
        assert seen["maintenance_obj"] is not None
        assert seen["maintenance_obj"].describe()["sync"]["running"] is False
        assert "maintenance" not in status_payload(manager)
        assert manager._maintenance is None
    finally:
        manager.stop()


def test_http_server_disabled_maintenance_is_not_reported(
    fixture_library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = clone_fixture(fixture_library, tmp_path / "HttpDisabled")
    manager = _make_manager(tmp_path, root, "http-disabled")
    seen: dict = {}

    class FakeUvicornServer:
        def __init__(
            self,
            config,
            *,
            startup_warning=None,
            startup_message=None,
        ) -> None:
            seen["startup_message"] = startup_message

        async def serve(self) -> None:
            seen["status"] = status_payload(manager)

    monkeypatch.setattr(
        http_server_module, "_GracefulUvicornServer", FakeUvicornServer
    )
    monkeypatch.setattr(
        http_server_module, "build_http_app", lambda server, manager, config: object()
    )
    try:
        asyncio.run(
            http_server_module.run_http_server_async(
                object(),
                manager,
                HttpConfig(host="127.0.0.1", port=8765),
                MaintenanceConfig(),
            )
        )
        assert "maintenance=" not in seen["startup_message"]
        assert "maintenance" not in seen["status"]
        assert manager._maintenance is None
    finally:
        manager.stop()


def test_http_write_triggers_debounced_sync_and_status_endpoint(
    fixture_library: Path, tmp_path: Path
) -> None:
    import httpx2
    from tests.test_http_server import _call_tool, _live_http_server, _mcp_session

    root = clone_fixture(fixture_library, tmp_path / "HttpWriteLib")
    manager = _make_manager(tmp_path, root, "http-write")
    calls: list[str] = []
    fired = threading.Event()

    def fake_sync(manager, config, *, trigger="periodic"):
        calls.append(trigger)
        fired.set()
        return {"status": "synced", "trigger": trigger}

    maintenance = MaintenanceManager(
        manager,
        MaintenanceConfig(sync_on_write=True, sync_debounce=0.05),
        initial_sync_delay=0.0,
        initial_budget_delay=0.0,
        run_sync=fake_sync,
        run_budget=lambda manager, config: {"status": "disabled"},
    )
    manager.attach_maintenance(maintenance)
    maintenance.start()

    async def scenario() -> None:
        async with _live_http_server(manager) as live:
            async with httpx2.AsyncClient(trust_env=False, timeout=10.0) as client:
                status = await client.get(live.url("/status"))
                assert status.status_code == 200
                payload = status.json()
                assert set(payload["maintenance"]) == {"sync", "budget"}
            async with _mcp_session(live) as (session, _init):
                saved = await _call_tool(
                    session,
                    "annex-lib-save",
                    {
                        "metadata": _metadata(
                            "HTTP Maint Entry", "https://example.test/http-maint"
                        ),
                        "request_id": "http-maint-1",
                    },
                )
                assert saved["status"] == "committed"

    try:
        asyncio.run(scenario())
        assert fired.wait(2.0), "HTTP write did not trigger maintenance sync"
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and len(calls) < 1:
            time.sleep(0.01)
        assert calls == ["write"]
    finally:
        maintenance.stop()
        manager.detach_maintenance()
        manager.stop()


# --------------------------------------------------------------------------- #
# 6. Review edge cases: sizing modes, partial drops, idle guard, shutdown
# --------------------------------------------------------------------------- #


@requires_annex
def test_disk_budget_mode_sizing_and_unlocked_eviction_factor(
    tmp_path: Path,
) -> None:
    root = _init_annex_repo(tmp_path)
    _annex_commit(root, "bundle/old.pdf", b"%PDF" + b"A" * 96, 1_600_000_000)
    _annex_commit(root, "bundle/new.pdf", b"%PDF" + b"B" * 96, 1_600_000_100)
    _git(root, "annex", "unlock", "--", "bundle/old.pdf", "bundle/new.pdf")
    _git(root, "commit", "-qm", "unlock budget files")
    _setup_annex_remote(root, tmp_path)
    git_dir = Path(_git_out(root, "rev-parse", "--absolute-git-dir"))
    assert _directory_bytes(git_dir / "annex" / "objects") == 200
    assert not (root / "bundle" / "old.pdf").is_symlink()
    assert (root / "bundle" / "old.pdf").stat().st_size == 100
    manager = _make_manager(tmp_path, root, "budget-modes")
    try:
        huge = 10_000 / (1024**3)
        disk = run_disk_budget(
            manager,
            MaintenanceConfig(
                budget_gib=huge,
                budget_mode="disk",
                budget_grace_days=0,
            ),
            now=time.time() + 10,
        )
        content = run_disk_budget(
            manager,
            MaintenanceConfig(
                budget_gib=huge,
                budget_mode="content",
                budget_grace_days=0,
            ),
            now=time.time() + 10,
        )
        assert disk["status"] == "within_budget"
        assert content["status"] == "within_budget"
        assert disk["usage_bytes"] == 400
        assert content["usage_bytes"] == 200

        # Disk usage 400, budget 250, soft limit int(250*0.95)=237:
        # excess=163, and each unlocked drop frees 100 object + 100 worktree
        # bytes = 200, so one drop is sufficient.
        evicted = run_disk_budget(
            manager,
            MaintenanceConfig(
                budget_gib=250 / (1024**3),
                budget_mode="disk",
                budget_grace_days=0,
            ),
            now=time.time() + 10,
        )
        assert evicted["status"] == "dropped"
        assert evicted["usage_bytes"] == 400
        assert evicted["excess_bytes"] == 163
        assert evicted["planned_files"] == 1
        assert evicted["planned_bytes"] == 200
        assert evicted["dropped_files"] == 1
        assert evicted["dropped_bytes"] == 200
        remaining = [
            path
            for path in ("bundle/old.pdf", "bundle/new.pdf")
            if probe_local_present(root / path)
        ]
        assert len(remaining) == 1
    finally:
        manager.stop()


@requires_annex
def test_disk_budget_verifies_every_file_after_partial_batch_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _init_annex_repo(tmp_path)
    _annex_commit(root, "bundle/a.pdf", b"%PDF" + b"A" * 96, 1_600_000_000)
    _annex_commit(root, "bundle/b.pdf", b"%PDF" + b"B" * 96, 1_600_000_100)
    _setup_annex_remote(root, tmp_path)
    manager = _make_manager(tmp_path, root, "budget-partial")
    refreshed: list[bool] = []
    original_refresh = manager.refresh_now

    def spy_refresh(*args, **kwargs):
        refreshed.append(True)
        return original_refresh(*args, **kwargs)

    monkeypatch.setattr(manager, "refresh_now", spy_refresh)
    original_git = maintenance_module._git
    observed: list[list[str]] = []

    def partial_git(cwd, *args, check=True):
        if args[:2] == ("annex", "drop"):
            names = list(args[args.index("--") + 1 :])
            observed.append(names)
            first = original_git(cwd, "annex", "drop", "--", names[0], check=False)
            return subprocess.CompletedProcess(
                ["git", *args], 1, first.stdout, first.stderr
            )
        return original_git(cwd, *args, check=check)

    monkeypatch.setattr(maintenance_module, "_git", partial_git)
    try:
        result = run_disk_budget(
            manager,
            MaintenanceConfig(
                budget_gib=_tiny_budget(),
                budget_grace_days=0,
            ),
            now=time.time() + 10,
        )
        assert observed == [["bundle/a.pdf", "bundle/b.pdf"]]
        assert result["status"] == "dropped"
        assert result["dropped_files"] == 1
        assert result["dropped_bytes"] == 100
        assert result["failed_files"] == ["bundle/b.pdf"]
        assert not (root / "bundle" / "a.pdf").exists()
        assert (root / "bundle" / "b.pdf").exists()
        assert refreshed == [True]
    finally:
        manager.stop()


@requires_annex
def test_maintenance_idle_git_guard_blocks_sync_and_budget(
    tmp_path: Path,
) -> None:
    root = _budget_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "idle-guard")
    try:
        git_dir = Path(_git_out(root, "rev-parse", "--absolute-git-dir"))
        (git_dir / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")

        with pytest.raises(WriteError) as sync_failure:
            run_background_sync(manager, MaintenanceConfig(sync_interval=60))
        assert sync_failure.value.code == "conflict"

        with pytest.raises(WriteError) as budget_failure:
            run_disk_budget(
                manager,
                MaintenanceConfig(
                    budget_gib=_tiny_budget(),
                    budget_grace_days=0,
                ),
                now=time.time() + 10,
            )
        assert budget_failure.value.code == "conflict"
        assert (root / "bundle" / "old.pdf").exists()
    finally:
        manager.stop()


def test_periodic_sync_clears_pending_write_deadline(tmp_path: Path) -> None:
    root = _init_annex_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "periodic-coalesce")
    calls: list[str] = []
    first_sync = threading.Event()

    def fake_sync(manager, config, *, trigger="periodic"):
        calls.append(trigger)
        first_sync.set()
        return {"status": "synced", "trigger": trigger}

    maintenance = MaintenanceManager(
        manager,
        MaintenanceConfig(
            sync_interval=5.0,
            sync_on_write=True,
            sync_debounce=0.5,
        ),
        initial_sync_delay=0.25,
        initial_budget_delay=0.0,
        run_sync=fake_sync,
        run_budget=lambda manager, config: {"status": "disabled"},
    )
    try:
        maintenance.start()
        maintenance.notify_write()
        assert first_sync.wait(2.0)
        # Long enough for the pre-existing write debounce to have fired if it
        # had not been coalesced into the periodic sync.
        time.sleep(0.65)
        assert calls == ["periodic"]
    finally:
        maintenance.stop(timeout=1.0)
        manager.stop()


def test_maintenance_stop_has_bounded_default_timeout(tmp_path: Path) -> None:
    signature = inspect.signature(MaintenanceManager.stop)
    assert signature.parameters["timeout"].default == 10.0

    root = _init_annex_repo(tmp_path)
    manager = _make_manager(tmp_path, root, "stalled-stop")
    started = threading.Event()
    release = threading.Event()

    def stalled_sync(manager, config, *, trigger="periodic"):
        started.set()
        release.wait(5.0)
        return {"status": "synced"}

    maintenance = MaintenanceManager(
        manager,
        MaintenanceConfig(sync_interval=0.01),
        initial_sync_delay=0.01,
        initial_budget_delay=0.0,
        run_sync=stalled_sync,
        run_budget=lambda manager, config: {"status": "disabled"},
    )
    try:
        maintenance.start()
        assert started.wait(2.0)
        before = time.monotonic()
        maintenance.stop(timeout=0.05)
        elapsed = time.monotonic() - before
        assert elapsed < 1.0
        assert maintenance._thread is not None and maintenance._thread.is_alive()
    finally:
        release.set()
        maintenance.stop(timeout=2.0)
        manager.stop()
