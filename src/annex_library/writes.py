"""Scoped Git writes and replay for MCP catalog operations."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .catalog import (
    METADATA_NAME as METADATA_FILE,
    SUMMARY_NAME as RECORD_FILE,
    Scanner,
    catalog_scope,
)
from ._locking import exclusive_file_lock
from .auto_id import generate_auto_id, has_sequence_token
from .classifications import get_classification
from .index import lookup_by_path
from .metadata_extract import extract_metadata
from .normalize import (
    clean_tag,
    clean_tags,
    normalize_tag,
    validate_tag_syntax,
)
from .refresh import IndexManager
from .spec import CatalogSpec, CollectionSpec, SpecError, load_spec
from .validation import validate_metadata


class WriteError(Exception):
    def __init__(self, code: str, message: str, **detail):
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass
class WritePlan:
    locator: dict
    records: dict[str, bytes] = field(default_factory=dict)
    attachments: dict[str, Path] = field(default_factory=dict)
    texts: dict[str, Path] = field(default_factory=dict)
    deletes: set[str] = field(default_factory=set)
    prune_dirs: set[str] = field(default_factory=set)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "--literal-pathspecs", "-C", str(root), *args], capture_output=True)
    if check and result.returncode:
        raise WriteError("git_failed", f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result


def _json(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _digest(path: Path, algorithm: str = "sha256") -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, algorithm).hexdigest()


def _ensure_safe(root: Path, relative: str) -> Path:
    dest = root / relative
    if not dest.is_relative_to(root) or ".." in Path(relative).parts or any(
        component.is_symlink() for component in (dest.parent, *dest.parent.parents) if component.is_relative_to(root)
    ):
        raise WriteError("conflict", f"Unsafe archive path: {relative}")
    return dest


def _clean_path(root: Path, path: str) -> None:
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", path).stdout
    target = _ensure_safe(root, path)
    tracked = _git(root, "ls-files", "-z", "--", path).stdout
    if status or ((target.exists() or target.is_symlink()) and not tracked):
        raise WriteError("conflict", f"Archive path has local changes: {path}", path=path)


def _committed(root: Path, request_key: str, payload: str) -> dict | None:
    marker = f"Annex-Library-Request: {request_key}"
    history = _git(root, "log", "--first-parent", "-z", "--format=%H%x00%B", "--fixed-strings", f"--grep={marker}").stdout
    parts = history.decode().split("\0")
    for sha, message in zip(parts[::2], parts[1::2]):
        lines = message.splitlines()
        if marker not in lines:
            continue
        if f"Annex-Library-Payload: {payload}" not in lines:
            raise WriteError("conflict", "request_id was already committed with a different payload")
        encoded = next(line.removeprefix("Annex-Library-Locator: ") for line in lines if line.startswith("Annex-Library-Locator: "))
        return {"commit_sha": sha, **json.loads(base64.urlsafe_b64decode(encoded))}
    return None


def _publish(manager: IndexManager, result: dict, *, replayed: bool) -> dict:
    try:
        manager.refresh_now()
    except Exception as exc:
        return {"status": "committed_index_pending", "replayed": replayed, **result, "index_error": str(exc)}
    return {"status": "committed", "replayed": replayed, **result}


def _save_attachments_md(name: str) -> bool:
    """Markdown attachments are Git text objects, not annex content."""
    return name.casefold().endswith(".md")


_WRITE_LOCKS: dict[str, threading.RLock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


def _write_thread_lock(path: Path) -> threading.RLock:
    key = str(path.absolute())
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = _WRITE_LOCKS[key] = threading.RLock()
        return lock


@contextmanager
def archive_write_lock(root: Path) -> Iterator[Path]:
    """Serialize archive-mutating Git/git-annex work across threads/processes.

    Yields the checkout's absolute ``git_dir``. Callers must not hold
    ``IndexManager._lock`` while doing network I/O inside this lock.
    """
    git_dir = Path(
        os.fsdecode(_git(root, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\r\n"))
    )
    lock_path = git_dir / "annex-library-write.lock"
    with _write_thread_lock(lock_path):
        with lock_path.open("a+b") as lock:
            with exclusive_file_lock(lock):
                yield git_dir


def _require_archive_root(root: Path) -> None:
    if _git(root, "rev-parse", "--show-prefix").stdout.strip():
        raise WriteError("invalid_argument", "Archive writes require the root of a Git checkout")


def _require_idle_git(root: Path, git_dir: Path) -> None:
    if any(
        (git_dir / name).exists()
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
    ):
        raise WriteError("conflict", "Finish the active Git operation before writing the archive")
    if _git(root, "ls-files", "--unmerged").stdout:
        raise WriteError("conflict", "Resolve the unmerged Git index before writing the archive")


def _validate_sync_args(remote: str | None, direction: object, content: object) -> None:
    if not isinstance(direction, str) or direction not in {"both", "push", "pull"}:
        raise WriteError(
            "invalid_argument",
            'direction must be one of "both", "push", or "pull"',
        )
    if not isinstance(content, bool):
        raise WriteError("invalid_argument", "content must be a boolean")
    if remote is None:
        return
    if not isinstance(remote, str) or not remote.strip():
        raise WriteError("invalid_argument", "remote must be a nonempty string")
    if remote.startswith("-"):
        raise WriteError("invalid_argument", "remote must not start with '-'")
    if any(
        character.isspace() or unicodedata.category(character).startswith("C")
        for character in remote
    ):
        raise WriteError(
            "invalid_argument",
            "remote must not contain whitespace or control characters",
        )


def _list_remotes(root: Path) -> list[str]:
    output = _git(root, "remote").stdout.decode("utf-8", errors="replace")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _remote_exists(root: Path, remote: str) -> bool:
    """Recognize standard Git remotes and git-annex special remotes."""
    if remote in _list_remotes(root):
        return True
    if _git(root, "remote", "get-url", "--", remote, check=False).returncode == 0:
        return True
    for key in (
        f"remote.{remote}.url",
        f"remote.{remote}.annex-uuid",
    ):
        if _git(root, "config", "--get", key, check=False).returncode == 0:
            return True
    return False


def _annex_initialized(root: Path, git_dir: Path) -> bool:
    if (git_dir / "annex").is_dir():
        return True
    result = _git(root, "config", "--get", "annex.uuid", check=False)
    return result.returncode == 0 and bool(result.stdout.strip())


def _current_head(root: Path) -> str | None:
    result = _git(root, "rev-parse", "--verify", "HEAD", check=False)
    if result.returncode:
        return None
    value = result.stdout.decode("utf-8", errors="replace").strip()
    return value or None


def _current_branch(root: Path) -> str | None:
    result = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if result.returncode:
        return None
    value = result.stdout.decode("utf-8", errors="replace").strip()
    return value or None


def _has_upstream(root: Path) -> bool:
    result = _git(
        root,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
        check=False,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def _run_sync_git(root: Path, *args: str) -> subprocess.CompletedProcess:
    result = _git(root, *args, check=False)
    if result.returncode:
        detail = (
            result.stderr.decode(errors="replace").strip()
            or result.stdout.decode(errors="replace").strip()
        )
        raise WriteError("git_failed", f"git {' '.join(args[:2])} failed: {detail}")
    return result


def _sync_annex(
    root: Path,
    *,
    remote: str | None,
    direction: str,
    content: bool,
) -> None:
    if direction in {"pull", "both"}:
        pull_args = ["annex", "pull", "--no-content"]
        if remote is not None:
            pull_args.append(remote)
        # Never ``annex pull --content``: on a repo with local ``wanted``
        # settings it can drop local PDFs while switching to pointer files.
        _run_sync_git(root, *pull_args)
        if content:
            get_args = ["annex", "get"]
            wanted = _git(root, "annex", "wanted", "here", check=False)
            if wanted.returncode == 0 and wanted.stdout.strip():
                get_args.append("--auto")
            if remote is not None:
                get_args.extend(["--from", remote])
            _run_sync_git(root, *get_args)
    if direction in {"push", "both"}:
        push_args = ["annex", "push", "--content" if content else "--no-content"]
        if remote is not None:
            push_args.append(remote)
        _run_sync_git(root, *push_args)


def _sync_plain_git(
    root: Path,
    *,
    remote: str | None,
    direction: str,
    remotes: list[str],
) -> str:
    target_remote = (
        remote
        if remote is not None
        else ("origin" if "origin" in remotes else remotes[0])
    )
    upstream = _has_upstream(root)
    branch = _current_branch(root)
    if direction in {"pull", "both"}:
        if remote is None and upstream:
            _run_sync_git(root, "pull", "--ff-only")
        else:
            result = _git(root, "pull", "--ff-only", target_remote, check=False)
            if result.returncode and branch:
                result = _git(
                    root, "pull", "--ff-only", target_remote, branch, check=False
                )
            if result.returncode:
                detail = (
                    result.stderr.decode(errors="replace").strip()
                    or result.stdout.decode(errors="replace").strip()
                )
                raise WriteError("git_failed", f"git pull failed: {detail}")
    if direction in {"push", "both"}:
        if remote is None and upstream:
            _run_sync_git(root, "push")
        else:
            _run_sync_git(root, "push", target_remote, "HEAD")
    return target_remote


def _needs_refresh_after_sync(
    manager: IndexManager,
    result: dict,
    *,
    direction: str,
) -> bool:
    if direction in {"pull", "both"} or result.get("updated"):
        return True
    try:
        return manager.is_stale()
    except Exception:
        return True


def _refresh_after_sync(
    manager: IndexManager,
    result: dict,
    *,
    direction: str,
) -> dict:
    if not _needs_refresh_after_sync(manager, result, direction=direction):
        return result
    try:
        manager.refresh_now()
    except Exception as exc:
        result["status"] = "synced_index_pending"
        result["index_error"] = str(exc)
    return result


def _sync_locked(
    manager: IndexManager,
    root: Path,
    git_dir: Path,
    *,
    remote: str | None,
    direction: str,
    content: bool,
    refresh_index: bool = True,
) -> dict:
    remotes = _list_remotes(root)
    if remote is not None:
        if not _remote_exists(root, remote):
            raise WriteError("not_found", f"No such Git remote: {remote}")
    elif not remotes:
        raise WriteError(
            "no_remote",
            "No Git remotes are configured for this Library checkout",
        )

    is_annex = _annex_initialized(root, git_dir)
    before_sha = _current_head(root)
    if is_annex:
        _sync_annex(root, remote=remote, direction=direction, content=content)
        effective_remote: str | list[str] = (
            remote if remote is not None else list(remotes)
        )
    else:
        effective_remote = _sync_plain_git(
            root,
            remote=remote,
            direction=direction,
            remotes=remotes,
        )
    after_sha = _current_head(root)
    changed = before_sha != after_sha
    result = {
        "status": "synced",
        "direction": direction,
        "remote": effective_remote,
        "annex": is_annex,
        "content": content,
        "head_before": before_sha,
        "head_after": after_sha,
        "updated": changed,
    }
    if refresh_index:
        _refresh_after_sync(manager, result, direction=direction)
    return result


def sync_archive(
    manager: IndexManager,
    *,
    remote: str | None = None,
    direction: str = "both",
    content: bool = True,
) -> dict:
    """Synchronize the Library checkout with configured Git/git-annex remotes."""
    _validate_sync_args(remote, direction, content)
    root = manager.index.library_root
    _require_archive_root(root)
    with archive_write_lock(root) as git_dir:
        _require_idle_git(root, git_dir)
        result = _sync_locked(
            manager,
            root,
            git_dir,
            remote=remote,
            direction=direction,
            content=content,
            refresh_index=False,
        )
    # Refresh outside the archive lock (and without manager._lock held during
    # network I/O) so concurrent search/status requests stay responsive.
    return _refresh_after_sync(manager, result, direction=direction)


def _auto_push(manager: IndexManager, root: Path, git_dir: Path, result: dict) -> dict:
    try:
        pushed = _sync_locked(
            manager,
            root,
            git_dir,
            remote=None,
            direction="push",
            content=True,
            refresh_index=False,
        )
    except Exception as exc:
        result["push"] = {"status": "failed", "error": str(exc)}
        return result
    result["push"] = {
        "status": "pushed",
        "remote": pushed["remote"],
        "annex": pushed["annex"],
        "updated": pushed["updated"],
    }
    return result


def execute_write(
    manager: IndexManager,
    operation: str,
    request_id: str | None,
    payload: dict,
    prepare: Callable[[Path], WritePlan],
) -> dict:
    if request_id is None:
        effective_request_id = f"auto-{uuid.uuid4()}"
    else:
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
            raise WriteError("invalid_argument", "A nonempty request_id of at most 256 characters is required")
        effective_request_id = request_id
    root = manager.index.library_root
    _require_archive_root(root)
    request_key = hashlib.sha256(effective_request_id.encode()).hexdigest()
    try:
        payload_digest = hashlib.sha256(_json({"operation": operation, **payload})).hexdigest()
    except (ValueError, TypeError) as exc:
        raise WriteError("invalid_argument", "The request must contain JSON-compatible values") from exc

    with archive_write_lock(root) as git_dir:
        with manager._lock:
            replay = _committed(root, request_key, payload_digest)
            if replay is not None:
                return _publish(
                    manager,
                    {"request_id": effective_request_id, **replay},
                    replayed=True,
                )
            _require_idle_git(root, git_dir)
            plan = prepare(root)
            if (
                not plan.records
                and not plan.attachments
                and not plan.texts
                and not plan.deletes
            ):
                manager.refresh_now()
                return {
                    "status": "unchanged",
                    "commit_sha": None,
                    "request_id": effective_request_id,
                    **plan.locator,
                }
            sha = _commit(root, plan, operation, request_key, payload_digest)
            committed = _publish(
                manager,
                {
                    "commit_sha": sha,
                    "request_id": effective_request_id,
                    **plan.locator,
                },
                replayed=False,
            )
        if getattr(manager, "auto_push", False):
            committed = _auto_push(manager, root, git_dir, committed)
    if committed.get("push", {}).get("status") != "pushed":
        notify = getattr(manager, "notify_write", None)
        if callable(notify):
            notify()
    return committed


def _prune_empty_dirs(root: Path, relative_dirs: set[str]) -> None:
    """Remove empty directories left under deleted bundles and empty ancestors up to root."""
    for rel in sorted(
        relative_dirs, key=lambda path: len(PurePosixPath(path).parts), reverse=True
    ):
        target = _ensure_safe(root, rel)
        if target.is_dir() and not target.is_symlink():
            for current, _dirs, _files in os.walk(target, topdown=False):
                current_path = Path(current)
                if current_path.is_symlink():
                    continue
                try:
                    if not any(current_path.iterdir()):
                        current_path.rmdir()
                except OSError:
                    pass
        for parent in target.parents:
            if parent == root or not parent.is_relative_to(root):
                break
            if parent.is_symlink() or not parent.is_dir():
                break
            try:
                if any(parent.iterdir()):
                    break
                parent.rmdir()
            except OSError:
                break


def _commit(root: Path, plan: WritePlan, operation: str, request_key: str, payload: str) -> str:
    write_paths = sorted(plan.records.keys() | plan.attachments.keys() | plan.texts.keys())
    delete_paths = sorted(plan.deletes)
    overlap = set(write_paths) & set(delete_paths)
    if overlap:
        first = sorted(overlap)[0]
        raise WriteError("conflict", f"Path cannot be both written and deleted: {first}", path=first)
    all_paths = sorted(set(write_paths) | set(delete_paths))

    backups: dict[str, bytes | None] = {}
    made_dirs = set()
    for path in write_paths:
        _clean_path(root, path)
        dest = root / path
        if dest.is_symlink() or (dest.exists() and not stat.S_ISREG(dest.stat().st_mode)):
            raise WriteError("conflict", f"Expected a regular archive file at {path}")
        backups[path] = dest.read_bytes() if dest.exists() else None
    for path in delete_paths:
        _clean_path(root, path)
        if not _git(root, "ls-files", "-z", "--", path).stdout:
            raise WriteError("conflict", f"Expected a tracked archive file at {path}", path=path)

    touched = []
    rm_started = False
    before_head = _git(root, "rev-parse", "HEAD").stdout
    encoded = base64.urlsafe_b64encode(_json(plan.locator)).decode()
    message = (
        f"Annex Library: {operation}\n\n"
        f"Annex-Library-Request: {request_key}\n"
        f"Annex-Library-Payload: {payload}\n"
        f"Annex-Library-Locator: {encoded}"
    )
    try:
        for relative in write_paths:
            dest = root / relative
            for folder in dest.parents:
                if folder == root or folder.exists():
                    break
                made_dirs.add(folder)
            dest.parent.mkdir(parents=True, exist_ok=True)
            touched.append(relative)
            if relative in plan.records:
                dest.write_bytes(plan.records[relative])
            elif relative in plan.texts:
                shutil.copyfile(plan.texts[relative], dest)
            else:
                shutil.copyfile(plan.attachments[relative], dest)
        if plan.records:
            _git(root, "add", "--", *plan.records)
        if plan.texts:
            _git(root, "add", "--", *plan.texts)
        if plan.attachments:
            _git(root, "annex", "add", "--force-large", "--", *plan.attachments)
            for relative in plan.attachments:
                if not _git(root, "annex", "lookupkey", "--", relative).stdout.strip():
                    raise WriteError("git_failed", f"Attachment was not staged in git-annex: {relative}")
        if delete_paths:
            rm_started = True
            _git(root, "rm", "--", *delete_paths)
        _git(root, "commit", "--only", "-m", message, "--", *all_paths)
    except BaseException as exc:
        committed = _committed(root, request_key, payload)
        if committed is not None:
            if plan.prune_dirs:
                _prune_empty_dirs(root, plan.prune_dirs)
            return committed["commit_sha"]
        if touched or rm_started:
            if _git(root, "rev-parse", "HEAD").stdout != before_head:
                raise WriteError(
                    "recovery_required",
                    "HEAD changed while the archive write failed",
                    paths=touched + (delete_paths if rm_started else []),
                ) from exc
            try:
                if touched:
                    rollback = _git(root, "reset", "--quiet", "HEAD", "--", *touched, check=False)
                    if rollback.returncode:
                        raise OSError(rollback.stderr.decode(errors="replace"))
                    for relative in touched:
                        dest = root / relative
                        previous = backups[relative]
                        if previous is None:
                            dest.unlink(missing_ok=True)
                        else:
                            dest.write_bytes(previous)
                    for folder in sorted(made_dirs, key=lambda path: len(path.parts), reverse=True):
                        if folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                if rm_started:
                    reset_rm = _git(root, "reset", "--quiet", "HEAD", "--", *delete_paths, check=False)
                    if reset_rm.returncode:
                        raise OSError(reset_rm.stderr.decode(errors="replace"))
                    restore_rm = _git(root, "checkout", "HEAD", "--", *delete_paths, check=False)
                    if restore_rm.returncode:
                        raise OSError(restore_rm.stderr.decode(errors="replace"))
            except OSError as cleanup:
                raise WriteError(
                    "recovery_required",
                    str(cleanup),
                    paths=touched + (delete_paths if rm_started else []),
                ) from exc
        if isinstance(exc, OSError):
            raise WriteError("write_failed", str(exc)) from exc
        raise
    if plan.prune_dirs:
        _prune_empty_dirs(root, plan.prune_dirs)
    return _git(root, "rev-parse", "HEAD").stdout.decode().strip()


def _slug(value: str, default: str) -> str:
    words = re.findall(r"[^\W_]+", value, flags=re.UNICODE)
    return "-".join(words)[:60].rstrip("-") or default


def render_metadata(fields: dict) -> bytes:
    return (json.dumps(fields, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _existing_attachment_matches(root: Path, path: str, staged: Path) -> bool:
    key = _git(root, "annex", "lookupkey", "--", path, check=False).stdout.decode().strip()
    match = re.match(r"(SHA(?:1|224|256|384|512))E?(?:-s\d+)?--([0-9a-f]+)(?:\.|$)", key)
    if match:
        return _digest(staged, match[1].lower()) == match[2]
    if key:
        raise WriteError("conflict", f"Cannot verify content equality for annex key {key}", path=path)
    original = root / path
    return original.is_file() and not original.is_symlink() and _digest(original) == _digest(staged)


def _merge_extracted(fields: dict, extracted: dict) -> None:
    for key, value in extracted.get("fields", {}).items():
        if key not in fields and value is not None:
            fields[key] = value
    new_sources = extracted.get("sources")
    if isinstance(new_sources, dict) and new_sources:
        existing = fields.get("sources")
        merged = dict(existing) if isinstance(existing, dict) else {}
        for source_name, payload in new_sources.items():
            merged.setdefault(source_name, payload)
        fields["sources"] = merged


def _stage_files(
    staged_files: list[str] | None,
    temp_dir: Path,
) -> tuple[dict[str, Path], Path | None]:
    """Copy staged file paths into ``temp_dir`` and return ``(staged, first_pdf)``.

    Files are copied with :func:`shutil.copyfile` so raw image bytes (EXIF
    headers included) reach git-annex exactly as staged.
    """
    staged: dict[str, Path] = {}
    first_pdf: Path | None = None
    for raw in staged_files or []:
        source = Path(raw)
        if not source.is_absolute() or not source.is_file():
            raise WriteError("invalid_argument", f"Expected an absolute path to a readable staged file: {raw}")
        if source.name.startswith(".") or source.name in {".", ".."} or any(ord(ch) < 32 for ch in source.name):
            raise WriteError("invalid_argument", f"Invalid staged attachment name: {source.name}")
        if source.name in staged:
            raise WriteError("conflict", f"Duplicate staged attachment name: {source.name}")
        copy = temp_dir / source.name
        try:
            shutil.copyfile(source, copy)
        except OSError as exc:
            raise WriteError("invalid_argument", f"Cannot read staged attachment: {raw}") from exc
        staged[source.name] = copy
        if first_pdf is None and source.suffix.casefold() == ".pdf":
            first_pdf = copy
    return staged, first_pdf


def save_record(
    manager: IndexManager,
    metadata: dict,
    staged_files: list[str] | None,
    request_id: str | None,
    *,
    local: bool = False,
) -> dict:
    if not isinstance(metadata, dict):
        raise WriteError("invalid_argument", "metadata must be a JSON object")
    if not isinstance(local, bool):
        raise WriteError("invalid_argument", "local must be a boolean")

    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    fields = dict(metadata)
    collection = fields.pop("collection", None)
    raw_body = fields.pop("body", None)
    if raw_body is None:
        body = ""
    elif not isinstance(raw_body, str):
        raise WriteError("invalid_argument", "metadata.body must be a Markdown string")
    else:
        body = raw_body if (not raw_body or raw_body.endswith("\n")) else raw_body + "\n"

    if collection is None or not isinstance(collection, str) or not collection.strip():
        raise WriteError("invalid_argument", "metadata.collection is required")
    col_spec = spec.collection(collection)
    if col_spec is None:
        raise WriteError(
            "collection_disabled",
            f"Collection {collection} is not enabled by config.json",
            collection=collection,
        )
    handler = get_classification(col_spec.classification)
    if (
        col_spec.auto_id is not None
        and col_spec.auto_id.field in fields
        and not col_spec.auto_id.allow_explicit
    ):
        raise WriteError(
            "invalid_argument",
            f"Collection {collection} allocates {col_spec.auto_id.field} automatically; "
            f"do not pass metadata.{col_spec.auto_id.field}",
        )

    with tempfile.TemporaryDirectory(prefix="annex-library-stage-") as temp:
        staged, first_pdf = _stage_files(staged_files, Path(temp))

        # Extract / enrich missing metadata from staged PDF and/or online lookup.
        if first_pdf is not None or col_spec.classification in {"doi", "isbn"}:
            extracted = extract_metadata(
                collection=collection,
                pdf_path=first_pdf,
                metadata=fields,
                local_only=local,
                spec=spec,
            )
            _merge_extracted(fields, extracted)

        fields.setdefault("stage", "library")
        fields.setdefault("captured", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        fields.setdefault("tags", [])
        if isinstance(fields["tags"], list) and all(
            isinstance(item, str) and validate_tag_syntax(item) is None
            for item in fields["tags"]
        ):
            fields["tags"] = clean_tags(fields["tags"])

        try:
            handler.normalize_save_fields(fields, col_spec)
        except ValueError as exc:
            raise WriteError("invalid_argument", str(exc)) from exc

        encoded_payload = {
            "collection": collection,
            "fields": fields,
            "body": body,
            "local": local,
            "attachments": {name: _digest(path) for name, path in staged.items()},
        }
        return execute_write(
            manager,
            "save",
            request_id,
            encoded_payload,
            lambda root: _prepare_save(root, collection, fields, body, staged, spec=spec),
        )


def _json_equal(a: object, b: object) -> bool:
    return a == b


def _record_pair_plan(
    root: Path,
    plan: WritePlan,
    meta_path: str,
    record_path: str,
    fields: dict,
    body: str,
) -> None:
    """Add metadata.json + summary.md when absent, or reuse exact equivalents."""
    meta_dest = _ensure_safe(root, meta_path)
    if not (meta_dest.exists() or meta_dest.is_symlink()):
        plan.records[meta_path] = render_metadata(fields)
    else:
        _clean_path(root, meta_path)
        if not meta_dest.is_file() or meta_dest.is_symlink():
            raise WriteError("conflict", f"Expected JSON at {meta_path}")
        try:
            current_fields = json.loads(meta_dest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WriteError("conflict", f"Invalid existing metadata at {meta_path}") from exc
        if not isinstance(current_fields, dict) or not _json_equal(current_fields, fields):
            raise WriteError(
                "conflict",
                "A different record already exists at this archive path",
                record_path=record_path,
                metadata_path=meta_path,
            )

    summary_dest = _ensure_safe(root, record_path)
    if not (summary_dest.exists() or summary_dest.is_symlink()):
        plan.records[record_path] = body.encode("utf-8")
    else:
        _clean_path(root, record_path)
        if not summary_dest.is_file() or summary_dest.is_symlink():
            raise WriteError("conflict", f"Expected Markdown at {record_path}")
        try:
            current_body = summary_dest.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise WriteError("conflict", f"Cannot read {record_path}") from exc
        if current_body != body:
            raise WriteError(
                "conflict",
                "A different summary.md already exists at this archive path",
                record_path=record_path,
            )


def _plan_attachments(
    root: Path,
    plan: WritePlan,
    prefix: str,
    staged: dict[str, Path],
    *,
    meta_path: str,
    record: str,
) -> None:
    """Plan staged files: markdown as Git text, everything else as annex content."""
    for name, source in staged.items():
        path = f"{prefix}/{name}"
        if path in {record, meta_path}:
            raise WriteError("conflict", "An attachment name collides with the record", path=path)
        dest = _ensure_safe(root, path)
        if dest.exists() or dest.is_symlink():
            _clean_path(root, path)
            if not _existing_attachment_matches(root, path, source):
                raise WriteError("conflict", f"Attachment name already exists with different contents: {name}", path=path)
        elif _save_attachments_md(name):
            plan.texts[path] = source
        else:
            plan.attachments[path] = source


def _prepare_save(
    root: Path,
    collection: str,
    fields: dict,
    body: str,
    staged: dict[str, Path],
    *,
    spec: CatalogSpec,
) -> WritePlan:
    fields = dict(fields)
    col_spec = spec.collection(collection)
    if col_spec is None:
        raise WriteError(
            "collection_disabled",
            f"Collection {collection} is not enabled by config.json",
            collection=collection,
        )
    handler = get_classification(col_spec.classification)
    title_slug = _slug(fields.get("title") if isinstance(fields.get("title"), str) else "", "Untitled")

    generated_id = False
    if col_spec.auto_id is not None and col_spec.auto_id.field not in fields:
        existing_ids = (
            _existing_ids_for_collection(root, col_spec)
            if has_sequence_token(col_spec.auto_id)
            else ()
        )
        try:
            fields[col_spec.auto_id.field] = generate_auto_id(
                col_spec.auto_id,
                fields,
                existing_ids=existing_ids,
                encode_fn=col_spec.encode_value,
            )
        except ValueError as exc:
            raise WriteError("invalid_argument", str(exc)) from exc
        generated_id = True

    if col_spec.template_values(fields) is None:
        problems = [
            problem
            for problem in validate_metadata(f"{collection}/_", collection, fields, spec=spec)
            if problem.get("severity") == "error"
        ]
        if problems:
            raise WriteError(
                "validation_failed",
                "Record metadata failed validation",
                diagnostics=problems,
            )
        raise WriteError("invalid_argument", f"Missing required template metadata for {collection}")

    try:
        bundle = handler.resolve_bundle(
            root,
            col_spec,
            fields,
            title_slug=title_slug,
            ensure_safe=_ensure_safe,
            conflict_error=lambda message, **detail: WriteError("conflict", message, **detail),
        )
    except ValueError as exc:
        problems = [
            problem
            for problem in validate_metadata(f"{collection}/_", collection, fields, spec=spec)
            if problem.get("severity") == "error" and problem.get("rule") != "bundle.name"
        ]
        if problems:
            raise WriteError(
                "validation_failed",
                "Record metadata failed validation",
                diagnostics=problems,
            ) from exc
        raise WriteError("invalid_argument", str(exc)) from exc
    if generated_id and (root / bundle).exists():
        raise WriteError(
            "conflict",
            f"Generated ID {fields[col_spec.auto_id.field]!r} collides with existing bundle {bundle}",
        )

    meta_path = f"{bundle}/{METADATA_FILE}"
    record = f"{bundle}/{RECORD_FILE}"
    asset_prefix = f"{bundle}/{col_spec.assets_dir}" if col_spec.assets_dir else bundle

    problems = [
        problem
        for problem in validate_metadata(bundle, collection, fields, spec=spec, metadata_path=meta_path)
        if problem.get("severity") == "error"
    ]
    if problems:
        raise WriteError("validation_failed", "Record metadata failed validation", diagnostics=problems)

    entry_id = col_spec.render_entry_id(fields)
    locator = {
        "entry_id": entry_id,
        "bundle": bundle,
        "record_path": record,
        "metadata_path": meta_path,
    }
    if col_spec.auto_id is not None and col_spec.auto_id.field in fields:
        locator[col_spec.auto_id.field] = fields[col_spec.auto_id.field]

    plan = WritePlan(locator)
    _record_pair_plan(root, plan, meta_path, record, fields, body)
    _plan_attachments(root, plan, asset_prefix, staged, meta_path=meta_path, record=record)
    return plan


def _existing_ids_for_collection(root: Path, col_spec: CollectionSpec) -> list[str]:
    """Collect existing auto-ID values for sequence-token templates."""
    auto_id = col_spec.auto_id
    if auto_id is None:
        return []
    collection_root = root / col_spec.name
    if not collection_root.is_dir():
        return []
    found: set[str] = set()
    for child in collection_root.iterdir():
        if child.is_dir():
            found.add(child.name)
    pattern = "/".join(["*"] * col_spec.bundle_depth + [METADATA_FILE])
    for meta_path in collection_root.glob(pattern):
        if not meta_path.is_file():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        value = data.get(auto_id.field)
        if isinstance(value, str) and value.strip():
            found.add(value.strip())
    return sorted(found)


def _resolve_edit_target(
    manager: IndexManager, path: str, *, spec: CatalogSpec
) -> tuple[str, str, str, str]:
    """Resolve a path or short ``entry_id`` to ``(collection, bundle, meta_path, summary_path)``."""
    cleaned = path.strip().rstrip("/")
    if not cleaned or "\x00" in cleaned:
        raise WriteError("invalid_argument", "Expected a Library-relative record path or entry_id")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise WriteError("invalid_argument", "Expected a Library-relative record path or entry_id")

    if "/" in cleaned:
        collection = parts[0]
        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                path=cleaned,
            )
        scope = catalog_scope(cleaned, spec=spec)
        if not scope:
            raise WriteError("invalid_argument", "Expected a Library-relative catalog record path")

    manager.ensure_fresh()
    with manager.index.reading():
        record = lookup_by_path(manager.index, cleaned)

    if record is not None:
        collection = record["collection"]
        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                path=cleaned,
            )
        return (
            collection,
            record["bundle"],
            record["extra"].get("metadata_path") or f"{record['bundle']}/{METADATA_FILE}",
            record["record_path"],
        )

    if "/" not in cleaned:
        if spec.enabled(cleaned):
            raise WriteError(
                "invalid_argument",
                f"Expected a catalog record path or entry_id, not collection root {cleaned!r}",
                path=cleaned,
            )
        raise WriteError("not_found", f"No catalog record for {cleaned!r}", path=cleaned)

    # Path-based fallback when index lookup missed (e.g., deleted or unindexed file).
    if cleaned.endswith(f"/{METADATA_FILE}") or cleaned.endswith(f"/{RECORD_FILE}"):
        bundle = PurePosixPath(cleaned).parent.as_posix()
    else:
        bundle = cleaned
    collection = bundle.split("/", 1)[0]
    return collection, bundle, f"{bundle}/{METADATA_FILE}", f"{bundle}/{RECORD_FILE}"


def edit_record(
    manager: IndexManager,
    path: str,
    revision: str,
    field_updates: dict,
    request_id: str | None,
    *,
    staged_files: list[str] | None = None,
) -> dict:
    if not isinstance(field_updates, dict):
        raise WriteError("invalid_argument", "field_updates must be a JSON object")
    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise WriteError("invalid_argument", "Expected the content revision returned by search")

    collection, bundle, meta_path, summary_path = _resolve_edit_target(manager, path, spec=spec)
    col_spec = spec.collection(collection)
    immutable = (
        set(col_spec.bundle.placeholders) | set(col_spec.entry_id.placeholders)
        if col_spec is not None
        else set()
    )
    if col_spec is not None and col_spec.classification == "doi":
        immutable.add("DOI")
    if immutable & field_updates.keys():
        raise WriteError("invalid_argument", "Catalog identifiers are fixed by the archive path")
    with tempfile.TemporaryDirectory(prefix="annex-library-stage-") as temp:
        staged, _ = _stage_files(staged_files, Path(temp))
        # Keep the payload identical to the pre-staged_files shape unless files were staged,
        # so existing request_id replays keep matching their committed digest.
        payload: dict[str, object] = {
            "path": meta_path,
            "revision": revision,
            "field_updates": field_updates,
        }
        if staged:
            payload["attachments"] = {name: _digest(p) for name, p in staged.items()}
        return execute_write(
            manager,
            "edit",
            request_id,
            payload,
            lambda root: _prepare_edit(
                root,
                collection,
                bundle,
                meta_path,
                summary_path,
                revision,
                field_updates,
                spec=spec,
                staged=staged,
            ),
        )


def _apply_edit_updates(
    updated: dict, fields: dict, field_updates: dict, *, meta_path: str
) -> None:
    """Apply edit-time transforms (generic ``$append`` array patching, tag cleaning) to ``updated``."""
    for key, patch in field_updates.items():
        if isinstance(patch, dict) and "$append" in patch:
            if set(patch.keys()) != {"$append"}:
                raise WriteError(
                    "validation_failed",
                    f"{key}.$append cannot be combined with other keys",
                    path=meta_path,
                )
            current = fields.get(key)
            if current is None:
                base: list = []
            elif isinstance(current, list):
                base = list(current)
            else:
                raise WriteError(
                    "validation_failed",
                    f"Existing {key} must be a JSON list before appending",
                    path=meta_path,
                )
            to_append = patch["$append"]
            if to_append is None:
                raise WriteError(
                    "validation_failed",
                    f"{key}.$append must not be null",
                    path=meta_path,
                )
            if isinstance(to_append, list):
                updated[key] = [*base, *to_append]
            else:
                updated[key] = [*base, to_append]
    if (
        "tags" in field_updates
        and isinstance(updated.get("tags"), list)
        and all(
            isinstance(item, str) and validate_tag_syntax(item) is None
            for item in updated["tags"]
        )
    ):
        updated["tags"] = clean_tags(updated["tags"])


def _prepare_edit(
    root: Path,
    collection: str,
    bundle: str,
    meta_path: str,
    summary_path: str,
    revision: str,
    field_updates: dict,
    *,
    spec: CatalogSpec,
    staged: dict[str, Path] | None = None,
) -> WritePlan:
    source = _ensure_safe(root, meta_path)
    if source.is_symlink() or not source.is_file():
        raise WriteError("conflict", "The selected record moved or was removed", path=meta_path)
    data = source.read_bytes()
    current_revision = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    if revision != current_revision:
        raise WriteError("conflict", "The record changed since search", path=meta_path, revision=current_revision)

    entries = Scanner(root, spec=spec).scan({
        meta_path: data,
        summary_path: (root / summary_path).read_bytes() if (root / summary_path).is_file() else b"",
    }).entries
    entry = next(
        (item for item in entries if (item.extra.get("metadata_path") or f"{item.bundle}/{METADATA_FILE}") == meta_path),
        None,
    )
    if entry is None:
        raise WriteError("invalid_argument", "The selected path is outside the editable catalog", path=meta_path)
    _clean_path(root, meta_path)
    try:
        fields = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise WriteError("validation_failed", f"Record must contain valid UTF-8 JSON: {exc}", path=meta_path) from exc
    if not isinstance(fields, dict):
        raise WriteError("validation_failed", "metadata.json must be a JSON object", path=meta_path)

    updated = {**fields, **field_updates}
    _apply_edit_updates(updated, fields, field_updates, meta_path=meta_path)
    existing = validate_metadata(bundle, collection, fields, spec=spec, metadata_path=meta_path)
    problems = [
        problem
        for problem in validate_metadata(bundle, collection, updated, spec=spec, metadata_path=meta_path)
        if problem.get("severity") == "error"
        and (
            problem not in existing
            or any(
                key in problem["rule"].split(".")[1:]
                or problem["message"].startswith((f"{key}[", f"{key}.", f"{key} "))
                for key in field_updates
            )
        )
    ]
    if problems:
        raise WriteError("validation_failed", "Record metadata failed validation", diagnostics=problems)

    locator = {
        "entry_id": entry.entry_id,
        "bundle": bundle,
        "record_path": summary_path,
        "metadata_path": meta_path,
    }
    plan = WritePlan(locator, {meta_path: render_metadata(updated)} if updated != fields else {})
    if staged:
        col_spec = spec.collection(collection)
        asset_prefix = (
            f"{bundle}/{col_spec.assets_dir}"
            if col_spec is not None and col_spec.assets_dir
            else bundle
        )
        _plan_attachments(root, plan, asset_prefix, staged, meta_path=meta_path, record=summary_path)
    return plan


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def _clean_tag_argument(values: list[str] | None, *, name: str) -> list[str] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise WriteError("invalid_argument", f"{name} must be a list of tags", field=name)
    for value in values:
        reason = validate_tag_syntax(value)
        if reason is not None:
            raise WriteError(
                "invalid_argument", f"invalid tag {value!r}: {reason}", field=name
            )
    return clean_tags(values)


def _apply_tag_mutation(
    current: list,
    *,
    add: list[str] | None,
    remove_norms: set[str],
    set_tags: list[str] | None,
    clear: bool,
) -> list:
    if clear:
        return []
    if set_tags is not None:
        return list(set_tags)
    remaining: list[object] = []
    for item in current:
        if isinstance(item, str) and normalize_tag(item) in remove_norms:
            continue
        remaining.append(item)
    if add:
        remaining.extend(add)
    if all(
        isinstance(item, str) and validate_tag_syntax(item) is None
        for item in remaining
    ):
        return clean_tags(remaining)
    return remaining


def _rewrite_rename_tags(
    current: list,
    *,
    from_norm: str,
    from_depth: int,
    clean_to: str,
) -> list:
    prefix = from_norm + "/"
    rewritten: list[object] = []
    for raw in current:
        if isinstance(raw, str) and validate_tag_syntax(raw) is None:
            cleaned = clean_tag(raw)
            norm = normalize_tag(cleaned)
            if norm == from_norm:
                rewritten.append(clean_to)
            elif norm.startswith(prefix):
                remainder = cleaned.split("/")[from_depth:]
                rewritten.append("/".join([clean_to, *remainder]))
            else:
                rewritten.append(cleaned)
        else:
            rewritten.append(raw)
    if all(
        isinstance(item, str) and validate_tag_syntax(item) is None
        for item in rewritten
    ):
        return clean_tags(rewritten)
    return rewritten


def _entry_id_for_target(
    manager: IndexManager,
    root: Path,
    *,
    collection: str,
    bundle: str,
    meta_path: str,
    summary_path: str,
    data: bytes,
    fields: dict,
    spec: CatalogSpec,
) -> str:
    with manager.index.reading():
        record = lookup_by_path(manager.index, meta_path)
    if record is not None:
        return record["entry_id"]
    summary_file = root / summary_path
    summary_bytes = b""
    if summary_file.is_file() and not summary_file.is_symlink():
        try:
            summary_bytes = summary_file.read_bytes()
        except OSError:
            summary_bytes = b""
    entries = Scanner(root, spec=spec).scan(
        {meta_path: data, summary_path: summary_bytes}
    ).entries
    entry = next(
        (
            item
            for item in entries
            if (item.extra.get("metadata_path") or f"{item.bundle}/{METADATA_FILE}")
            == meta_path
        ),
        None,
    )
    if entry is not None:
        return entry.entry_id
    col_spec = spec.collection(collection)
    if col_spec is not None:
        try:
            rendered = col_spec.render_entry_id(fields)
        except ValueError:
            rendered = ""
        if rendered:
            return rendered
    return bundle.split("/", 1)[-1] if "/" in bundle else bundle


def tag_records(
    manager: IndexManager,
    *,
    paths: list[str] | None = None,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    set_tags: list[str] | None = None,
    clear: bool = False,
    revision: str | None = None,
    rename_from: str | None = None,
    rename_to: str | None = None,
    request_id: str | None = None,
) -> dict:
    """Add, remove, replace, clear or globally rename hierarchical tags."""
    if rename_from is not None or rename_to is not None:
        if rename_from is None or rename_to is None:
            raise WriteError(
                "invalid_argument", "rename_from and rename_to must both be provided"
            )
        if (
            paths is not None
            or add is not None
            or remove is not None
            or set_tags is not None
            or clear
            or revision is not None
        ):
            raise WriteError(
                "invalid_argument",
                "Global rename cannot be combined with paths, add, remove, "
                "set_tags, clear, or revision",
            )
        reason = validate_tag_syntax(rename_from)
        if reason is not None:
            raise WriteError(
                "invalid_argument",
                f"invalid tag {rename_from!r}: {reason}",
                field="rename_from",
            )
        reason = validate_tag_syntax(rename_to)
        if reason is not None:
            raise WriteError(
                "invalid_argument",
                f"invalid tag {rename_to!r}: {reason}",
                field="rename_to",
            )
        clean_from = clean_tag(rename_from)
        clean_to = clean_tag(rename_to)
        if clean_from == clean_to:
            raise WriteError(
                "invalid_argument", "rename_from and rename_to must differ"
            )
        try:
            spec = load_spec(manager.index.library_root)
        except SpecError as exc:
            raise WriteError("invalid_config", str(exc)) from exc

        manager.ensure_fresh()
        with manager.index.reading() as conn:
            rows = conn.execute(
                "SELECT entry_id, collection, bundle, record_path, tags_json, extra_json "
                "FROM entries"
            ).fetchall()
        from_norm = normalize_tag(clean_from)
        prefix = from_norm + "/"
        matched = []
        for row in rows:
            try:
                tags = json.loads(row["tags_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(tags, list):
                continue
            if any(
                isinstance(tag, str)
                and validate_tag_syntax(tag) is None
                and (
                    normalize_tag(tag) == from_norm
                    or normalize_tag(tag).startswith(prefix)
                )
                for tag in tags
            ):
                matched.append(row)
        disabled = sorted(
            {
                row["collection"]
                for row in matched
                if not spec.enabled(row["collection"])
            }
        )
        if disabled:
            collection = disabled[0]
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                collection=collection,
            )
        targets = []
        for row in matched:
            try:
                extra = json.loads(row["extra_json"]) if row["extra_json"] else {}
            except (TypeError, json.JSONDecodeError):
                extra = {}
            meta_path = (
                extra.get("metadata_path") if isinstance(extra, dict) else None
            ) or f"{row['bundle']}/{METADATA_FILE}"
            targets.append({"entry_id": row["entry_id"], "meta_path": meta_path})
        from_depth = len(clean_from.split("/"))

        def prepare(root: Path) -> WritePlan:
            updated_items: list[dict] = []
            unchanged_items: list[str] = []
            records: dict[str, bytes] = {}
            for target in targets:
                meta_path = target["meta_path"]
                source = _ensure_safe(root, meta_path)
                if source.is_symlink() or not source.is_file():
                    raise WriteError(
                        "conflict",
                        "The selected record moved or was removed",
                        path=meta_path,
                    )
                data = source.read_bytes()
                _clean_path(root, meta_path)
                try:
                    fields = json.loads(data.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError) as exc:
                    raise WriteError(
                        "validation_failed",
                        f"Record must contain valid UTF-8 JSON: {exc}",
                        path=meta_path,
                    ) from exc
                if not isinstance(fields, dict):
                    raise WriteError(
                        "validation_failed",
                        "metadata.json must be a JSON object",
                        path=meta_path,
                    )
                tags_before = fields.get("tags")
                current_tags = tags_before if isinstance(tags_before, list) else []
                new_tags = _rewrite_rename_tags(
                    current_tags,
                    from_norm=from_norm,
                    from_depth=from_depth,
                    clean_to=clean_to,
                )
                updated = {**fields, "tags": new_tags}
                if updated != fields:
                    new_bytes = render_metadata(updated)
                    records[meta_path] = new_bytes
                    updated_items.append(
                        {
                            "entry_id": target["entry_id"],
                            "metadata_path": meta_path,
                            "revision": _git_blob_sha(new_bytes),
                            "tags_before": tags_before,
                            "tags_after": new_tags,
                        }
                    )
                else:
                    unchanged_items.append(target["entry_id"])
            locator = {
                "operation": "rename",
                "updated": updated_items,
                "unchanged": unchanged_items,
                "summary": {
                    "matched": len(targets),
                    "updated": len(updated_items),
                    "unchanged": len(unchanged_items),
                },
            }
            return WritePlan(locator, records)

        payload = {
            "mode": "rename",
            "rename_from": clean_from,
            "rename_to": clean_to,
        }
        return execute_write(manager, "tag", request_id, payload, prepare)

    if not isinstance(paths, list) or not paths or not all(
        isinstance(path, str) and path.strip() for path in paths
    ):
        raise WriteError(
            "invalid_argument",
            "paths must be a non-empty list of record paths or entry_ids",
        )

    cleaned_add = _clean_tag_argument(add, name="add")
    cleaned_remove = _clean_tag_argument(remove, name="remove")
    cleaned_set = _clean_tag_argument(set_tags, name="set_tags")
    if set_tags is not None and (
        add is not None or remove is not None or clear
    ):
        raise WriteError(
            "invalid_argument",
            "set_tags cannot be combined with add, remove, or clear",
        )
    if clear and (
        add is not None or remove is not None or set_tags is not None
    ):
        raise WriteError(
            "invalid_argument",
            "clear cannot be combined with add, remove, or set_tags",
        )
    if not (
        (cleaned_add is not None and len(cleaned_add) > 0)
        or (cleaned_remove is not None and len(cleaned_remove) > 0)
        or cleaned_set is not None
        or clear
    ):
        raise WriteError(
            "invalid_argument",
            "At least one of add, remove, set_tags, or clear is required",
        )
    if cleaned_add and cleaned_remove:
        overlap = {normalize_tag(tag) for tag in cleaned_add} & {
            normalize_tag(tag) for tag in cleaned_remove
        }
        if overlap:
            raise WriteError(
                "invalid_argument",
                "add and remove must not contain the same tag",
                tags=sorted(overlap),
            )
    if revision is not None:
        if not isinstance(revision, str) or not re.fullmatch(
            r"[0-9a-f]{40}", revision
        ):
            raise WriteError(
                "invalid_argument", "Expected the content revision returned by search"
            )
        if len(paths) != 1:
            raise WriteError(
                "invalid_argument",
                "revision can only be used when updating a single entry",
            )
    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    normalized_paths = [path.strip().rstrip("/") for path in paths]
    targets: list[tuple[str, str, str, str]] = []
    seen_meta: set[str] = set()
    for path in normalized_paths:
        collection, bundle, meta_path, summary_path = _resolve_edit_target(
            manager, path, spec=spec
        )
        if meta_path in seen_meta:
            continue
        seen_meta.add(meta_path)
        targets.append((collection, bundle, meta_path, summary_path))
    if revision is not None and len(targets) != 1:
        raise WriteError(
            "invalid_argument",
            "revision can only be used when updating a single entry",
        )

    remove_norms = {normalize_tag(tag) for tag in cleaned_remove or []}
    payload = {
        "mode": "update",
        "paths": normalized_paths,
        "meta_paths": [target[2] for target in targets],
        "add": cleaned_add,
        "remove": cleaned_remove,
        "set_tags": cleaned_set,
        "clear": bool(clear),
        "revision": revision,
    }

    def prepare(root: Path) -> WritePlan:
        updated_items: list[dict] = []
        unchanged_items: list[str] = []
        records: dict[str, bytes] = {}
        for collection, bundle, meta_path, summary_path in targets:
            source = _ensure_safe(root, meta_path)
            if source.is_symlink() or not source.is_file():
                raise WriteError(
                    "conflict",
                    "The selected record moved or was removed",
                    path=meta_path,
                )
            data = source.read_bytes()
            if revision is not None:
                current_revision = _git_blob_sha(data)
                if revision != current_revision:
                    raise WriteError(
                        "conflict",
                        "The record changed since search",
                        path=meta_path,
                        revision=current_revision,
                    )
            _clean_path(root, meta_path)
            try:
                fields = json.loads(data.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise WriteError(
                    "validation_failed",
                    f"Record must contain valid UTF-8 JSON: {exc}",
                    path=meta_path,
                ) from exc
            if not isinstance(fields, dict):
                raise WriteError(
                    "validation_failed",
                    "metadata.json must be a JSON object",
                    path=meta_path,
                )

            entry_id = _entry_id_for_target(
                manager,
                root,
                collection=collection,
                bundle=bundle,
                meta_path=meta_path,
                summary_path=summary_path,
                data=data,
                fields=fields,
                spec=spec,
            )
            tags_before = fields.get("tags")
            current_tags = tags_before if isinstance(tags_before, list) else []
            new_tags = _apply_tag_mutation(
                current_tags,
                add=cleaned_add,
                remove_norms=remove_norms,
                set_tags=cleaned_set,
                clear=bool(clear),
            )
            updated = {**fields, "tags": new_tags}
            existing = validate_metadata(
                bundle, collection, fields, spec=spec, metadata_path=meta_path
            )
            problems = [
                problem
                for problem in validate_metadata(
                    bundle, collection, updated, spec=spec, metadata_path=meta_path
                )
                if problem.get("severity") == "error"
                and (
                    problem not in existing
                    or problem["rule"].rsplit(".", 1)[-1] == "tags"
                )
            ]
            if problems:
                raise WriteError(
                    "validation_failed",
                    "Record metadata failed validation",
                    diagnostics=problems,
                )
            if updated != fields:
                new_bytes = render_metadata(updated)
                records[meta_path] = new_bytes
                updated_items.append(
                    {
                        "entry_id": entry_id,
                        "metadata_path": meta_path,
                        "revision": _git_blob_sha(new_bytes),
                        "tags_before": tags_before,
                        "tags_after": new_tags,
                    }
                )
            else:
                unchanged_items.append(entry_id)
        locator = {
            "operation": "update",
            "updated": updated_items,
            "unchanged": unchanged_items,
            "summary": {
                "matched": len(targets),
                "updated": len(updated_items),
                "unchanged": len(unchanged_items),
            },
        }
        return WritePlan(locator, records)

    return execute_write(manager, "tag", request_id, payload, prepare)


def _resolve_delete_target(
    manager: IndexManager,
    path: str,
    *,
    spec: CatalogSpec,
) -> tuple[str, str, str, str, dict | None]:
    """Resolve a path or short ``entry_id`` to ``(collection, bundle, meta_path, summary_path, record)``."""
    cleaned = path.strip().rstrip("/")
    if not cleaned or "\x00" in cleaned:
        raise WriteError("invalid_argument", "Expected a Library-relative record path or entry_id")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise WriteError("invalid_argument", "Expected a Library-relative record path or entry_id")

    if "/" in cleaned:
        collection = parts[0]
        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                path=cleaned,
            )
        scope = catalog_scope(cleaned, spec=spec)
        if not scope:
            raise WriteError(
                "invalid_argument",
                "Expected a Library-relative catalog record path",
                path=cleaned,
            )

    with manager.index.reading():
        record = lookup_by_path(manager.index, cleaned)

    if record is not None:
        collection = record["collection"]
        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                path=cleaned,
            )
        bundle = record["bundle"]
        meta_path = record["extra"].get("metadata_path") or f"{bundle}/{METADATA_FILE}"
        summary_path = record["record_path"] or f"{bundle}/{RECORD_FILE}"
        return collection, bundle, meta_path, summary_path, record

    if "/" not in cleaned:
        if spec.enabled(cleaned):
            raise WriteError(
                "invalid_argument",
                f"Expected a catalog record path or entry_id, not collection root {cleaned!r}",
                path=cleaned,
            )
        raise WriteError("not_found", f"No catalog record for {cleaned!r}", path=cleaned)

    if cleaned.endswith(f"/{METADATA_FILE}") or cleaned.endswith(f"/{RECORD_FILE}"):
        bundle = PurePosixPath(cleaned).parent.as_posix()
    else:
        bundle = cleaned
    collection = bundle.split("/", 1)[0]
    col_spec = spec.collection(collection)
    if col_spec is None:
        raise WriteError(
            "collection_disabled",
            f"Collection {collection} is not enabled by config.json",
            path=cleaned,
        )
    if len(bundle.split("/")) != 1 + col_spec.bundle_depth:
        raise WriteError(
            "invalid_argument",
            "Expected a Library-relative catalog record path",
            path=cleaned,
        )
    return collection, bundle, f"{bundle}/{METADATA_FILE}", f"{bundle}/{RECORD_FILE}", None


def delete_records(
    manager: IndexManager,
    *,
    paths: list[str],
    revisions: list[str],
    request_id: str | None = None,
) -> dict:
    """Delete one or more catalog bundles in one atomic Git commit (``git rm`` only)."""
    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(path, str) and path.strip() for path in paths)
    ):
        raise WriteError(
            "invalid_argument",
            "paths must be a non-empty list of record paths or entry_ids",
        )
    if (
        not isinstance(revisions, list)
        or not revisions
        or not all(
            isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision)
            for revision in revisions
        )
    ):
        raise WriteError(
            "invalid_argument",
            "revisions must be a non-empty list of 40-character Git blob SHA-1 revisions",
        )
    if len(paths) != len(revisions):
        raise WriteError(
            "invalid_argument",
            "revisions must have the same length as paths",
        )

    normalized_paths: list[str] = []
    for raw_path in paths:
        cleaned = raw_path.strip().rstrip("/")
        if not cleaned or "\x00" in cleaned:
            raise WriteError(
                "invalid_argument",
                "Expected a Library-relative record path or entry_id",
            )
        if any(part in {"", ".", ".."} for part in cleaned.split("/")):
            raise WriteError(
                "invalid_argument",
                "Expected a Library-relative record path or entry_id",
            )
        normalized_paths.append(cleaned)

    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    payload = {
        "paths": normalized_paths,
        "revisions": list(revisions),
    }

    def prepare(root: Path) -> WritePlan:
        manager.ensure_fresh()
        resolved_revisions: dict[str, str] = {}
        deletes: set[str] = set()
        prune_dirs: set[str] = set()
        deleted_items: list[dict] = []

        for raw_path, expected_revision in zip(normalized_paths, revisions):
            collection, bundle, meta_path, summary_path, record = _resolve_delete_target(
                manager, raw_path, spec=spec
            )
            col_spec = spec.collection(collection)
            if col_spec is None:
                raise WriteError(
                    "collection_disabled",
                    f"Collection {collection} is not enabled by config.json",
                    path=raw_path,
                )
            if len(bundle.split("/")) != 1 + col_spec.bundle_depth:
                raise WriteError(
                    "invalid_argument",
                    "Expected a Library-relative catalog record path",
                    path=raw_path,
                )
            if bundle in resolved_revisions:
                if resolved_revisions[bundle] != expected_revision:
                    raise WriteError(
                        "invalid_argument",
                        f"Conflicting revisions provided for the same record: {meta_path}",
                        path=meta_path,
                    )
                continue
            resolved_revisions[bundle] = expected_revision

            meta_dest = _ensure_safe(root, meta_path)
            if not (meta_dest.exists() or meta_dest.is_symlink()):
                if record is not None:
                    raise WriteError(
                        "conflict",
                        "The selected record moved or was removed",
                        path=meta_path,
                    )
                raise WriteError(
                    "not_found",
                    f"No catalog record for {raw_path!r}",
                    path=raw_path,
                )
            if meta_dest.is_symlink() or not meta_dest.is_file():
                raise WriteError(
                    "conflict",
                    f"Expected a regular archive file at {meta_path}",
                    path=meta_path,
                )

            data = meta_dest.read_bytes()
            current_revision = _git_blob_sha(data)
            if expected_revision != current_revision:
                raise WriteError(
                    "conflict",
                    "The record changed since search",
                    path=meta_path,
                    revision=current_revision,
                )

            bundle_status = _git(
                root,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--",
                bundle,
            ).stdout
            if bundle_status:
                raise WriteError(
                    "conflict",
                    f"Archive bundle has local changes or untracked files: {bundle}",
                    path=bundle,
                )

            raw_tracked = _git(root, "ls-files", "-z", "--", bundle).stdout
            prefix = bundle + "/"
            tracked_files = sorted(
                tracked_path
                for item in raw_tracked.split(b"\0")
                if item
                and (tracked_path := item.decode("utf-8", "surrogateescape")).startswith(
                    prefix
                )
            )
            if not tracked_files or meta_path not in tracked_files:
                raise WriteError(
                    "conflict",
                    f"Archive bundle is not tracked in Git: {bundle}",
                    path=bundle,
                )
            for tracked_path in tracked_files:
                _ensure_safe(root, tracked_path)

            if record is not None:
                entry_id = record["entry_id"]
            else:
                try:
                    parsed = json.loads(data.decode("utf-8"))
                    fields = parsed if isinstance(parsed, dict) else {}
                except (UnicodeError, json.JSONDecodeError):
                    fields = {}
                entry_id = _entry_id_for_target(
                    manager,
                    root,
                    collection=collection,
                    bundle=bundle,
                    meta_path=meta_path,
                    summary_path=summary_path,
                    data=data,
                    fields=fields,
                    spec=spec,
                )

            deletes.update(tracked_files)
            prune_dirs.add(bundle)
            deleted_items.append(
                {
                    "entry_id": entry_id,
                    "collection": collection,
                    "bundle": bundle,
                    "record_path": summary_path,
                    "metadata_path": meta_path,
                    "revision": current_revision,
                    "removed_files": tracked_files,
                }
            )

        locator = {
            "deleted": deleted_items,
            "summary": {
                "deleted": len(deleted_items),
                "removed_files": len(deletes),
            },
        }
        return WritePlan(locator, deletes=deletes, prune_dirs=prune_dirs)

    return execute_write(manager, "delete", request_id, payload, prepare)
