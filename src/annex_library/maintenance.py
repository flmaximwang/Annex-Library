"""Opt-in background git-annex sync and local disk budget maintenance.

This module is only started by the persistent Streamable HTTP MCP server. It
never creates Git commits and never runs ``git annex add``: background sync may
pull/push Git and git-annex state and copy/get content using explicit safe
commands, while budget eviction only drops files that have another verified
copy and never uses ``--force``.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from .catalog import probe_local_present
from .config import MaintenanceConfig
from .refresh import IndexManager
from .writes import (
    WriteError,
    _annex_initialized,
    _current_head,
    _git,
    _list_remotes,
    _remote_exists,
    _require_archive_root,
    _require_idle_git,
    _run_sync_git,
    _sync_plain_git,
    archive_write_lock,
)

PROTECTED_EXTENSIONS = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".csv",
        ".tsv",
        ".bib",
        ".ris",
        ".tex",
        ".html",
        ".htm",
        ".xml",
        ".ipynb",
        ".py",
        ".sh",
        ".js",
        ".ts",
        ".css",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".heic",
    }
)

DROP_BATCH_SIZE = 50
_KEY_SIZE_RE = re.compile(r"-s(\d+)--")


def _configured_remotes(root: Path) -> list[str]:
    remotes = _list_remotes(root)
    proc = _git(
        root,
        "config",
        "--name-only",
        "--get-regexp",
        r"^remote\..*\.annex-uuid$",
        check=False,
    )
    if proc.returncode == 0:
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            name = line.strip()
            if not (name.startswith("remote.") and name.endswith(".annex-uuid")):
                continue
            remote = name[len("remote.") : -len(".annex-uuid")]
            if remote and remote not in remotes:
                remotes.append(remote)
    return remotes


def _annex_find_entries(root: Path, *args: str) -> list[tuple[str, str]]:
    proc = _run_sync_git(
        root,
        "annex",
        "find",
        *args,
        "--format=${file}\\t${key}\\n",
    )
    entries: list[tuple[str, str]] = []
    for line in proc.stdout.decode("utf-8", "surrogateescape").splitlines():
        if not line:
            continue
        path, _, key = line.partition("\t")
        if path:
            entries.append((path, key))
    return entries


def _annex_present_paths(root: Path) -> set[str]:
    proc = _git(
        root,
        "annex",
        "find",
        "--in=here",
        "--format=${file}\\n",
        check=False,
    )
    if proc.returncode != 0:
        return set()
    return {
        line
        for line in proc.stdout.decode("utf-8", "surrogateescape").splitlines()
        if line
    }


def run_background_sync(
    manager: IndexManager,
    config: MaintenanceConfig,
    *,
    trigger: str = "periodic",
) -> dict:
    """Run one safe, non-committing background sync pass."""
    root = manager.index.library_root
    _require_archive_root(root)
    before_head: str | None = None
    after_head: str | None = None
    is_annex = False
    fetched_count = 0
    changed = False
    remotes: list[str] = []
    with archive_write_lock(root) as git_dir:
        _require_idle_git(root, git_dir)
        remotes = _configured_remotes(root)
        if not remotes:
            return {"status": "skipped", "reason": "no_remote", "trigger": trigger}
        is_annex = _annex_initialized(root, git_dir)
        before_head = _current_head(root)
        if is_annex:
            if config.sync_content_remote is not None:
                remote = config.sync_content_remote
                if not _remote_exists(root, remote):
                    raise WriteError("not_found", f"No such Git remote: {remote}")
                _run_sync_git(root, "annex", "copy", "--to", remote, "--auto")
            _run_sync_git(root, "annex", "sync", "--no-commit", "--no-content")
            if config.sync_get:
                present_before = _annex_present_paths(root)
                _run_sync_git(root, "annex", "get", "--auto")
                present_after = _annex_present_paths(root)
                fetched_count = len(present_after - present_before)
        else:
            _sync_plain_git(
                root,
                remote=None,
                direction="both",
                remotes=remotes,
            )
        after_head = _current_head(root)
        changed = before_head != after_head

    should_refresh = changed or fetched_count > 0
    if not should_refresh:
        try:
            should_refresh = manager.is_stale()
        except Exception:
            should_refresh = True
    if should_refresh:
        manager.refresh_now()
    return {
        "status": "synced",
        "trigger": trigger,
        "annex": is_annex,
        "remotes": remotes,
        "head_before": before_head,
        "head_after": after_head,
        "updated": changed,
        "files_fetched": fetched_count,
        "content_remote": config.sync_content_remote if is_annex else None,
    }


def _directory_bytes(path: Path) -> int:
    """Count regular-file bytes under ``path`` without shelling out to du.

    Hardlinks are counted once by ``(st_dev, st_ino)`` so a hardlinked annex
    object store or worktree copy does not inflate usage.
    """
    total = 0
    seen: set[tuple[int, int]] = set()
    try:
        root_stat = path.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(root_stat.st_mode):
        return 0
    stack = [path]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                stack.append(Path(entry.path))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (info.st_dev, info.st_ino)
            if key in seen:
                continue
            seen.add(key)
            total += info.st_size
    return total


def _key_size(key: str) -> int | None:
    match = _KEY_SIZE_RE.search(key)
    return int(match.group(1)) if match else None


def _first_added_timestamps(root: Path) -> dict[str, int]:
    proc = _git(
        root,
        "-c",
        "core.quotePath=false",
        "log",
        "--diff-filter=A",
        "--no-renames",
        "--name-only",
        "--format=@@%ct",
        check=False,
    )
    if proc.returncode != 0:
        return {}
    timestamps: dict[str, int] = {}
    current: int | None = None
    for line in proc.stdout.decode("utf-8", "surrogateescape").splitlines():
        if line.startswith("@@"):
            try:
                current = int(line[2:].strip())
            except ValueError:
                current = None
            continue
        if current is None or not line:
            continue
        existing = timestamps.get(line)
        if existing is None or current < existing:
            timestamps[line] = current
    return timestamps


def _annex_thin(root: Path) -> bool:
    proc = _git(root, "config", "--bool", "--get", "annex.thin", check=False)
    return proc.returncode == 0 and proc.stdout.strip() == b"true"


@dataclass
class _Candidate:
    path: str
    key: str
    size: int
    worktree_extra: int
    unlocked: bool
    added_ts: int | None = None


def _candidate_size(root: Path, path: str, key: str) -> tuple[int, bool]:
    full = root / path
    unlocked = False
    try:
        info = full.lstat()
    except OSError:
        return _key_size(key) or 0, False
    if stat.S_ISLNK(info.st_mode):
        try:
            size = full.stat().st_size
        except OSError:
            size = _key_size(key) or 0
        return size, False
    unlocked = stat.S_ISREG(info.st_mode)
    size = info.st_size if unlocked else (_key_size(key) or 0)
    if unlocked:
        key_size = _key_size(key)
        if key_size is not None:
            size = info.st_size
    return size, unlocked


def _collect_budget_candidates(
    root: Path, config: MaintenanceConfig
) -> tuple[list[_Candidate], int]:
    """Return local candidates with verified remote backups and usage bytes."""
    remote = config.effective_budget_remote
    if remote is not None:
        if not _remote_exists(root, remote):
            raise WriteError("not_found", f"No such Git remote: {remote}")
        entries = _annex_find_entries(root, "--in=here", f"--in={remote}")
    else:
        entries = _annex_find_entries(root, "--in=here", "--copies=2")

    thin = _annex_thin(root)
    disk_mode = config.budget_mode == "disk"
    candidates: list[_Candidate] = []
    for path, key in entries:
        size, unlocked = _candidate_size(root, path, key)
        worktree_extra = 0
        if disk_mode and not thin and unlocked:
            key_size = _key_size(key)
            full = root / path
            try:
                info = full.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and key_size is not None
                    and info.st_size == key_size
                ):
                    worktree_extra = info.st_size
            except OSError:
                pass
        candidates.append(
            _Candidate(
                path=path,
                key=key,
                size=size,
                worktree_extra=worktree_extra,
                unlocked=unlocked,
            )
        )
    git_dir = Path(
        os.fsdecode(_git(root, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\r\n"))
    )
    if disk_mode:
        usage_bytes = _directory_bytes(git_dir / "annex" / "objects")
        if not thin:
            usage_bytes += sum(candidate.worktree_extra for candidate in candidates)
    else:
        usage_bytes = sum(candidate.size for candidate in candidates)
    return candidates, usage_bytes


def _rewrite_pointer(root: Path, path: str) -> bool:
    """Rewrite an unlocked annex worktree file to its index pointer blob."""
    pointer = _git(root, "cat-file", "-p", f":{path}", check=False)
    if pointer.returncode != 0:
        return False
    full = root / path
    if full.is_symlink():
        return False
    try:
        full.write_bytes(pointer.stdout)
    except OSError:
        return False
    _git(root, "update-index", "--refresh", "--", path, check=False)
    return True


def _annex_object_present(git_dir: Path, key: str) -> bool:
    objects = git_dir / "annex" / "objects"
    if not objects.is_dir():
        return False
    try:
        return any(
            candidate.is_file() and candidate.name == key
            for candidate in objects.rglob(key)
        )
    except OSError:
        return False


def _verify_dropped(
    root: Path, git_dir: Path, candidate: _Candidate
) -> bool:
    full = root / candidate.path
    if probe_local_present(full):
        if not candidate.unlocked:
            return False
        # git-annex dropped the object but left the full unlocked worktree copy.
        in_here = _git(
            root,
            "annex",
            "find",
            "--in=here",
            "--",
            candidate.path,
            check=False,
        ).stdout.strip()
        if in_here and _annex_object_present(git_dir, candidate.key):
            return False
        if not _rewrite_pointer(root, candidate.path):
            return False
    elif candidate.unlocked:
        # Refresh the index stat cache after git-annex rewrote the pointer.
        _git(root, "update-index", "--refresh", "--", candidate.path, check=False)
    return not probe_local_present(full)


def _drop_planned(
    root: Path,
    git_dir: Path,
    selected: list[_Candidate],
    state: dict,
    *,
    disk_mode: bool = True,
) -> tuple[int, int, list[str]]:
    dropped_files = 0
    dropped_bytes = 0
    failed: list[str] = []
    for offset in range(0, len(selected), DROP_BATCH_SIZE):
        batch = selected[offset : offset + DROP_BATCH_SIZE]
        names = [candidate.path for candidate in batch]
        _git(root, "annex", "drop", "--", *names, check=False)
        for candidate in batch:
            if _verify_dropped(root, git_dir, candidate):
                dropped_files += 1
                dropped_bytes += _freed_bytes(candidate, disk_mode=disk_mode)
                state["dropped_files"] = dropped_files
            else:
                failed.append(candidate.path)
    return dropped_files, dropped_bytes, failed


def _freed_bytes(candidate: _Candidate, *, disk_mode: bool) -> int:
    return candidate.size + (
        candidate.worktree_extra if disk_mode else 0
    )


def run_disk_budget(
    manager: IndexManager,
    config: MaintenanceConfig,
    *,
    now: float | None = None,
) -> dict:
    """Evict oldest locally present annex files down to the budget."""
    if config.budget_gib is None:
        return {"status": "disabled"}
    root = manager.index.library_root
    _require_archive_root(root)
    state = {"dropped_files": 0}
    try:
        with archive_write_lock(root) as git_dir:
            _require_idle_git(root, git_dir)
            if not _annex_initialized(root, git_dir):
                return {"status": "skipped", "reason": "not_annex"}
            budget_bytes = int(config.budget_gib * 1024**3)
            candidates, usage_bytes = _collect_budget_candidates(root, config)
            soft_limit = int(budget_bytes * 0.95)
            base = {
                "usage_bytes": usage_bytes,
                "budget_bytes": budget_bytes,
                "soft_limit_bytes": soft_limit,
                "present_files": len(candidates),
            }
            if usage_bytes <= budget_bytes:
                return {
                    "status": "within_budget",
                    "excess_bytes": 0,
                    "eligible_files": 0,
                    "planned_files": 0,
                    "planned_bytes": 0,
                    "dropped_files": 0,
                    "dropped_bytes": 0,
                    "dry_run": bool(config.budget_dry_run),
                    **base,
                }
            excess = usage_bytes - soft_limit
            base["excess_bytes"] = excess

            current_ts = time.time() if now is None else float(now)
            added = _first_added_timestamps(root)
            grace_cutoff = current_ts - config.budget_grace_days * 86400.0
            eligible: list[_Candidate] = []
            protected_skipped = 0
            grace_skipped = 0
            for candidate in candidates:
                suffix = PurePosixPath(candidate.path).suffix.lower()
                if suffix in PROTECTED_EXTENSIONS:
                    protected_skipped += 1
                    continue
                added_ts = added.get(candidate.path)
                if added_ts is None or added_ts > grace_cutoff:
                    grace_skipped += 1
                    continue
                candidate.added_ts = added_ts
                eligible.append(candidate)

            eligible.sort(
                key=lambda candidate: (
                    candidate.added_ts if candidate.added_ts is not None else 0,
                    -candidate.size,
                    candidate.path,
                )
            )
            selected: list[_Candidate] = []
            planned_bytes = 0
            disk_mode = config.budget_mode == "disk"
            for candidate in eligible:
                if planned_bytes >= excess:
                    break
                selected.append(candidate)
                planned_bytes += _freed_bytes(candidate, disk_mode=disk_mode)

            details = {
                **base,
                "eligible_files": len(eligible),
                "protected_skipped": protected_skipped,
                "grace_skipped": grace_skipped,
                "planned_files": len(selected),
                "planned_bytes": planned_bytes,
                "dropped_files": 0,
                "dropped_bytes": 0,
                "dry_run": bool(config.budget_dry_run),
            }
            if config.budget_dry_run:
                return {"status": "dry_run", **details}
            if not selected:
                return {
                    "status": "skipped",
                    "reason": "no_candidates",
                    **details,
                }
            dropped_files, dropped_bytes, failed = _drop_planned(
                root, git_dir, selected, state, disk_mode=disk_mode
            )
            state["dropped_files"] = dropped_files
            return {
                "status": "dropped",
                **details,
                "dropped_files": dropped_files,
                "dropped_bytes": dropped_bytes,
                "failed_files": failed,
            }
    finally:
        if state["dropped_files"] > 0:
            with suppress(Exception):
                manager.refresh_now()


@dataclass
class _ComponentState:
    last_run_at: float | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_duration_ms: float | None = None
    last_result: dict | None = None

    def snapshot(self) -> dict:
        return {
            "last_run_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.last_run_at)
            )
            if self.last_run_at is not None
            else None,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "last_duration_ms": self.last_duration_ms,
            "last_result": self.last_result,
        }


class MaintenanceManager:
    """Single serialized background worker for sync and disk budget runs."""

    def __init__(
        self,
        manager: IndexManager,
        config: MaintenanceConfig,
        initial_sync_delay: float = 5.0,
        initial_budget_delay: float = 15.0,
        *,
        run_sync: Callable[..., dict] | None = None,
        run_budget: Callable[..., dict] | None = None,
    ) -> None:
        for name, value in (
            ("initial_sync_delay", initial_sync_delay),
            ("initial_budget_delay", initial_budget_delay),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not (value >= 0)
                or value != value
                or value == float("inf")
            ):
                raise ValueError(f"{name} must be a non-negative finite number")
        self._manager = manager
        self._config = config
        self._initial_sync_delay = float(initial_sync_delay)
        self._initial_budget_delay = float(initial_budget_delay)
        self._run_sync_override = run_sync
        self._run_budget_override = run_budget
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None
        self._running = False
        self._stopping = False
        self._next_sync: float | None = None
        self._next_budget: float | None = None
        self._write_deadline: float | None = None
        self._sync_state = _ComponentState()
        self._budget_state = _ComponentState()

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._write_deadline = None
            now = time.monotonic()
            if self._config.sync_interval is not None:
                self._next_sync = now + min(
                    self._initial_sync_delay, self._config.sync_interval
                )
            else:
                self._next_sync = None
            if self._config.budget_enabled:
                self._next_budget = now + min(
                    self._initial_budget_delay, self._config.budget_interval
                )
            else:
                self._next_budget = None
            self._running = True
            self._thread = threading.Thread(
                target=self._loop,
                name="annex-library-maintenance",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float | None = 10.0) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        with self._condition:
            if thread is None or not thread.is_alive():
                self._running = False
                self._thread = None

    def notify_write(self) -> None:
        if not self._config.sync_on_write:
            return
        with self._condition:
            if not self._running or self._stopping:
                return
            self._write_deadline = time.monotonic() + self._config.sync_debounce
            self._condition.notify_all()

    def _loop(self) -> None:
        try:
            while True:
                with self._condition:
                    while not self._stopping:
                        now = time.monotonic()
                        periodic_due = (
                            self._config.sync_interval is not None
                            and self._next_sync is not None
                            and now >= self._next_sync
                        )
                        write_due = (
                            self._config.sync_on_write
                            and self._write_deadline is not None
                            and now >= self._write_deadline
                        )
                        budget_due = (
                            self._config.budget_enabled
                            and self._next_budget is not None
                            and now >= self._next_budget
                        )
                        if periodic_due or write_due or budget_due:
                            break
                        waits: list[float] = []
                        if (
                            self._config.sync_interval is not None
                            and self._next_sync is not None
                        ):
                            waits.append(self._next_sync - now)
                        if (
                            self._config.sync_on_write
                            and self._write_deadline is not None
                        ):
                            waits.append(self._write_deadline - now)
                        if (
                            self._config.budget_enabled
                            and self._next_budget is not None
                        ):
                            waits.append(self._next_budget - now)
                        timeout = max(0.0, min(waits)) if waits else None
                        self._condition.wait(timeout)
                    else:
                        return
                    if periodic_due or write_due:
                        if periodic_due:
                            trigger = "periodic"
                            self._write_deadline = None
                        else:
                            trigger = "write"
                            self._write_deadline = None
                        task = ("sync", trigger, periodic_due)
                    else:
                        task = ("budget", "periodic", False)

                kind, trigger, periodic_due = task
                if kind == "sync":
                    self._run_sync(trigger)
                    if periodic_due and self._config.sync_interval is not None:
                        with self._condition:
                            self._next_sync = (
                                time.monotonic() + self._config.sync_interval
                            )
                else:
                    self._run_budget()
                    if self._config.budget_enabled:
                        with self._condition:
                            self._next_budget = (
                                time.monotonic() + self._config.budget_interval
                            )
        finally:
            with self._condition:
                self._running = False

    def _record_success(
        self,
        state: _ComponentState,
        *,
        run_at: float,
        result: object,
        duration_ms: float,
    ) -> None:
        result_dict = result if isinstance(result, dict) else {"result": result}
        status = result_dict.get("status")
        error = result_dict.get("index_error") or result_dict.get("error")
        with self._condition:
            state.last_run_at = run_at
            state.last_status = str(status) if status is not None else "ok"
            state.last_error = str(error) if error else None
            state.last_duration_ms = round(duration_ms, 1)
            state.last_result = result_dict

    def _record_failure(
        self,
        state: _ComponentState,
        *,
        run_at: float,
        exc: BaseException,
        duration_ms: float,
    ) -> None:
        message = f"{type(exc).__name__}: {exc}"
        with self._condition:
            state.last_run_at = run_at
            state.last_status = "error"
            state.last_error = message
            state.last_duration_ms = round(duration_ms, 1)
            state.last_result = None

    def _run_sync(self, trigger: str) -> None:
        started = time.perf_counter()
        run_at = time.time()
        try:
            runner = self._run_sync_override or run_background_sync
            result = runner(
                self._manager, self._config, trigger=trigger
            )
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            print(
                f"annex-library maintenance sync failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._record_failure(
                self._sync_state, run_at=run_at, exc=exc, duration_ms=duration
            )
            return
        duration = (time.perf_counter() - started) * 1000.0
        self._record_success(
            self._sync_state,
            run_at=run_at,
            result=result,
            duration_ms=duration,
        )

    def _run_budget(self) -> None:
        started = time.perf_counter()
        run_at = time.time()
        try:
            runner = self._run_budget_override or run_disk_budget
            result = runner(self._manager, self._config)
        except Exception as exc:
            duration = (time.perf_counter() - started) * 1000.0
            print(
                f"annex-library maintenance budget failed: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._record_failure(
                self._budget_state, run_at=run_at, exc=exc, duration_ms=duration
            )
            return
        duration = (time.perf_counter() - started) * 1000.0
        self._record_success(
            self._budget_state,
            run_at=run_at,
            result=result,
            duration_ms=duration,
        )

    def describe(self) -> dict:
        with self._condition:
            sync_state = self._sync_state.snapshot()
            budget_state = self._budget_state.snapshot()
            running = self._running
        return {
            "sync": {
                "enabled": self._config.sync_enabled,
                "running": running,
                "interval": self._config.sync_interval,
                "on_write": self._config.sync_on_write,
                "debounce": self._config.sync_debounce,
                "content_remote": self._config.sync_content_remote,
                "get": self._config.sync_get,
                **sync_state,
            },
            "budget": {
                "enabled": self._config.budget_enabled,
                "running": running,
                "budget_gib": self._config.budget_gib,
                "interval": self._config.budget_interval,
                "mode": self._config.budget_mode,
                "grace_days": self._config.budget_grace_days,
                "effective_remote": self._config.effective_budget_remote,
                "dry_run": self._config.budget_dry_run,
                **budget_state,
            },
        }
