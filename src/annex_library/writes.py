"""Scoped Git writes and replay for MCP catalog operations."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .catalog import (
    COLLECTIONS,
    METADATA_NAME as METADATA_FILE,
    SUMMARY_NAME as RECORD_FILE,
    VIDEO_COLLECTIONS,
    Scanner,
    catalog_scope,
)
from .index import lookup_by_path
from .metadata_extract import extract_metadata
from .normalize import (
    clean_tag,
    clean_tags,
    normalize_doi,
    normalize_tag,
    parse_iso_date,
    validate_tag_syntax,
)
from .refresh import IndexManager
from .spec import CatalogSpec, SpecError, load_spec
from .validation import (
    DOI,
    ISBN_NAME,
    canonical_isbn,
    isbn_digits,
    validate_metadata,
)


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


def execute_write(
    manager: IndexManager,
    operation: str,
    request_id: str | None,
    payload: dict,
    prepare: Callable[[Path], WritePlan],
) -> dict:
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
        raise WriteError("invalid_argument", "A nonempty request_id of at most 256 characters is required")
    root = manager.index.library_root
    git_dir = Path(os.fsdecode(_git(root, "rev-parse", "--absolute-git-dir").stdout.rstrip(b"\n")))
    if _git(root, "rev-parse", "--show-prefix").stdout.strip():
        raise WriteError("invalid_argument", "Archive writes require the root of a Git checkout")
    request_key = hashlib.sha256(request_id.encode()).hexdigest()
    try:
        payload_digest = hashlib.sha256(_json({"operation": operation, **payload})).hexdigest()
    except (ValueError, TypeError) as exc:
        raise WriteError("invalid_argument", "The request must contain JSON-compatible values") from exc

    lock_path = git_dir / "annex-library-write.lock"
    with _write_thread_lock(lock_path):
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with manager._lock:
                    replay = _committed(root, request_key, payload_digest)
                    if replay is not None:
                        return _publish(manager, replay, replayed=True)
                    if any((git_dir / name).exists() for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")):
                        raise WriteError("conflict", "Finish the active Git operation before writing the archive")
                    if _git(root, "ls-files", "--unmerged").stdout:
                        raise WriteError("conflict", "Resolve the unmerged Git index before writing the archive")
                    plan = prepare(root)
                    if not plan.records and not plan.attachments and not plan.texts:
                        manager.refresh_now()
                        return {"status": "unchanged", "commit_sha": None, **plan.locator}
                    sha = _commit(root, plan, operation, request_key, payload_digest)
                    return _publish(manager, {"commit_sha": sha, **plan.locator}, replayed=False)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _commit(root: Path, plan: WritePlan, operation: str, request_key: str, payload: str) -> str:
    paths = sorted(plan.records.keys() | plan.attachments.keys() | plan.texts.keys())
    backups: dict[str, bytes | None] = {}
    made_dirs = set()
    for path in paths:
        _clean_path(root, path)
        dest = root / path
        if dest.is_symlink() or (dest.exists() and not stat.S_ISREG(dest.stat().st_mode)):
            raise WriteError("conflict", f"Expected a regular archive file at {path}")
        backups[path] = dest.read_bytes() if dest.exists() else None

    touched = []
    before_head = _git(root, "rev-parse", "HEAD").stdout
    encoded = base64.urlsafe_b64encode(_json(plan.locator)).decode()
    message = (
        f"Annex Library: {operation}\n\n"
        f"Annex-Library-Request: {request_key}\n"
        f"Annex-Library-Payload: {payload}\n"
        f"Annex-Library-Locator: {encoded}"
    )
    try:
        for relative in paths:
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
        _git(root, "commit", "--only", "-m", message, "--", *paths)
    except BaseException as exc:
        committed = _committed(root, request_key, payload)
        if committed is not None:
            return committed["commit_sha"]
        if touched:
            if _git(root, "rev-parse", "HEAD").stdout != before_head:
                raise WriteError("recovery_required", "HEAD changed while the archive write failed", paths=touched) from exc
            rollback = _git(root, "reset", "--quiet", "HEAD", "--", *touched, check=False)
            try:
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
            except OSError as cleanup:
                raise WriteError("recovery_required", str(cleanup), paths=touched) from exc
        if isinstance(exc, OSError):
            raise WriteError("write_failed", str(exc)) from exc
        raise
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

    fields = dict(metadata)
    collection = fields.pop("collection", None)
    raw_body = fields.pop("body", None)
    if raw_body is None:
        body = ""
    elif not isinstance(raw_body, str):
        raise WriteError("invalid_argument", "metadata.body must be a Markdown string")
    else:
        body = raw_body if (not raw_body or raw_body.endswith("\n")) else raw_body + "\n"

    if "id" in fields:
        raise WriteError("invalid_argument", "The service allocates Misc and SelfHosted IDs")
    if collection is None and "video_id" in fields:
        raise WriteError(
            "invalid_argument",
            "metadata.collection is required for the video collections",
        )
    if collection is not None and (not isinstance(collection, str) or collection not in COLLECTIONS):
        raise WriteError("invalid_argument", f"Save supports the collections: {', '.join(COLLECTIONS)}")

    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    with tempfile.TemporaryDirectory(prefix="annex-library-stage-") as temp:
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
            copy = Path(temp) / source.name
            try:
                shutil.copyfile(source, copy)
            except OSError as exc:
                raise WriteError("invalid_argument", f"Cannot read staged attachment: {raw}") from exc
            staged[source.name] = copy
            if first_pdf is None and source.suffix.casefold() == ".pdf":
                first_pdf = copy

        # Determine collection when omitted.
        pre_extracted: dict | None = None
        if collection is None:
            if "doi" in fields:
                collection = "DOI"
            elif "isbn" in fields:
                collection = "ISBN"
            elif first_pdf is not None:
                pre_extracted = extract_metadata(
                    collection=None,
                    pdf_path=first_pdf,
                    metadata=fields,
                    local_only=local,
                    spec=spec,
                )
                inferred = pre_extracted["collection"]
                if inferred in {"DOI", "ISBN"}:
                    collection = inferred
                elif raw_body is not None:
                    collection = "Misc"
                else:
                    collection = "SelfHosted"
            elif raw_body is not None:
                collection = "Misc"
            else:
                raise WriteError("invalid_argument", "metadata.collection is required for this save")

        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                collection=collection,
            )

        # Extract / enrich missing metadata from staged PDF and/or online lookup.
        if pre_extracted is not None and pre_extracted["collection"] == collection:
            _merge_extracted(fields, pre_extracted)
        elif first_pdf is not None or collection in {"DOI", "ISBN"}:
            if collection in {"DOI", "ISBN", "SelfHosted"}:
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

        if collection == "DOI":
            doi = fields.get("doi")
            normalized = normalize_doi(doi) if isinstance(doi, str) else ""
            if not DOI.fullmatch(normalized) or "\\" in normalized or "\x00" in normalized:
                raise WriteError("invalid_argument", "metadata.doi must be a valid archive DOI")
            fields["doi"] = normalized
        elif collection == "ISBN":
            isbn = canonical_isbn(fields.get("isbn"))
            if isbn is None:
                raise WriteError("invalid_argument", "metadata.isbn must be a valid ISBN-10 or ISBN-13")
            fields["isbn"] = isbn
        elif collection in VIDEO_COLLECTIONS:
            video_id = fields.get("video_id")
            if not isinstance(video_id, str) or not _valid_video_id(video_id):
                raise WriteError("invalid_argument", "metadata.video_id must be a platform identifier without separators")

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


def _valid_video_id(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and not any(char in value for char in "/\\\x00")
        and not any(char.isspace() for char in value)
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
    title_slug = _slug(fields.get("title") if isinstance(fields.get("title"), str) else "", "Untitled")

    if collection in {"Misc", "SelfHosted"}:
        allocated_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        fields["id"] = allocated_id
        rel_bundle = col_spec.render_bundle(fields, wildcard=title_slug)
        bundle = f"{collection}/{rel_bundle}"
        _ensure_safe(root, bundle)
        if (root / bundle).exists():
            raise WriteError("conflict", "Allocated timestamp is already in use. Retry the request.")
    elif collection == "ISBN":
        bundle = _isbn_bundle(root, fields["isbn"])
        existing_isbn = bundle.removeprefix("ISBN/ISBN-")
        if existing_isbn != fields["isbn"] and isbn_digits(existing_isbn) == isbn_digits(fields["isbn"]):
            fields["isbn"] = existing_isbn
    elif collection == "DOI":
        rel_bundle = col_spec.render_bundle(fields, wildcard=title_slug)
        paper_root = root / "DOI"
        _ensure_safe(root, "DOI/placeholder")
        candidates = (
            [p.name for p in paper_root.iterdir() if p.is_dir() and p.name.casefold() == rel_bundle.casefold()]
            if paper_root.is_dir()
            else []
        )
        if len(candidates) > 1:
            raise WriteError("conflict", "Multiple archive directories have this DOI")
        if candidates:
            bundle = f"DOI/{candidates[0]}"
        else:
            # Preserve canonical arXiv casing on first creation.
            if rel_bundle.lower().startswith("doi-10.48550_arxiv."):
                rel_bundle = "DOI-10.48550_arXiv." + rel_bundle[len("doi-10.48550_arxiv.") :]
            bundle = f"DOI/{rel_bundle}"
    else:
        assert collection in VIDEO_COLLECTIONS
        bundle = _video_bundle(root, collection, fields, col_spec=col_spec, title_slug=title_slug)

    meta_path = f"{bundle}/{METADATA_FILE}"
    record = f"{bundle}/{RECORD_FILE}"
    asset_prefix = bundle if collection in {"DOI", "ISBN"} else f"{bundle}/assets"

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
    if collection in {"Misc", "SelfHosted"}:
        locator["id"] = fields["id"]

    plan = WritePlan(locator)
    _record_pair_plan(root, plan, meta_path, record, fields, body)
    _plan_attachments(root, plan, asset_prefix, staged, meta_path=meta_path, record=record)
    return plan


def _isbn_bundle(root: Path, isbn: str) -> str:
    """Resolve the ISBN bundle, reusing one canonical directory per ISBN."""
    digits = isbn_digits(isbn)
    book_root = root / "ISBN"
    _ensure_safe(root, "ISBN/placeholder")
    if not book_root.is_dir():
        return f"ISBN/ISBN-{isbn}"
    matches = []
    malformed = []
    for name in sorted(p.name for p in book_root.iterdir() if p.is_dir()):
        if not name.startswith("ISBN-"):
            continue
        candidate = name[5:]
        if isbn_digits(candidate) != digits and not isbn_digits(candidate).startswith(digits):
            continue
        if ISBN_NAME.fullmatch(name):
            matches.append(name)
        else:
            malformed.append(name)
    if len(matches) > 1:
        raise WriteError("conflict", f"Multiple archive directories hold this ISBN: {', '.join(matches)}")
    if matches:
        return f"ISBN/{matches[0]}"
    if malformed:
        raise WriteError(
            "conflict",
            f"An ISBN directory with an unverified suffix already exists: {', '.join(malformed)}",
        )
    return f"ISBN/ISBN-{isbn}"


def _video_bundle(root: Path, collection: str, fields: dict, *, col_spec, title_slug: str) -> str:
    """Resolve the video bundle path from ``col_spec.bundle``."""
    video_id = fields["video_id"]
    published = str(fields.get("published", ""))
    if collection != "Vimeo":
        match = re.search(r"\d{4}-\d{2}-\d{2}", published)
        if match is None or parse_iso_date(match[0]) is None:
            raise WriteError("invalid_argument", "metadata.published must carry a YYYY-MM-DD publication date")

    values = col_spec.template_values(fields)
    if values is None:
        problems = [
            problem
            for problem in validate_metadata(
                f"{collection}/{video_id}",
                collection,
                fields,
                spec=CatalogSpec(schema=1, formats={}, collections={collection: col_spec}, source="file"),
                metadata_path=f"{collection}/{video_id}/{METADATA_FILE}",
            )
            if problem.get("severity") == "error"
        ]
        if problems:
            raise WriteError("validation_failed", "Record metadata failed validation", diagnostics=problems)
        raise WriteError("invalid_argument", f"Missing required template metadata for {collection}")

    rel_bundle = col_spec.render_bundle(fields, wildcard=title_slug)
    bundle = f"{collection}/{rel_bundle}"
    _ensure_safe(root, f"{collection}/{video_id}/placeholder")
    if col_spec.bundle_depth == 2:
        parent = root / collection / video_id
        folder = rel_bundle.split("/", 1)[1]
        if parent.is_dir():
            existing = sorted(p.name for p in parent.iterdir() if p.is_dir())
            if existing and existing != [folder]:
                raise WriteError(
                    "conflict",
                    f"Video {video_id} is already archived as {existing[0]}",
                    bundle=f"{collection}/{video_id}/{existing[0]}",
                )
    return bundle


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
        scope = catalog_scope(cleaned, spec=spec)
        if not scope:
            raise WriteError("invalid_argument", "Expected a Library-relative catalog record path")
        collection = parts[0]
        if not spec.enabled(collection):
            raise WriteError(
                "collection_disabled",
                f"Collection {collection} is not enabled by config.json",
                path=cleaned,
            )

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
) -> dict:
    if not isinstance(field_updates, dict):
        raise WriteError("invalid_argument", "field_updates must be a JSON object")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise WriteError("invalid_argument", "Expected the content revision returned by search")
    immutable = {"doi", "DOI", "id", "pmid", "arxiv_id", "video_id", "isbn"}
    if immutable & field_updates.keys():
        raise WriteError("invalid_argument", "Catalog identifiers are fixed by the archive path")

    try:
        spec = load_spec(manager.index.library_root)
    except SpecError as exc:
        raise WriteError("invalid_config", str(exc)) from exc

    collection, bundle, meta_path, summary_path = _resolve_edit_target(manager, path, spec=spec)
    return execute_write(
        manager,
        "edit",
        request_id,
        {"path": meta_path, "revision": revision, "field_updates": field_updates},
        lambda root: _prepare_edit(root, collection, bundle, meta_path, summary_path, revision, field_updates, spec=spec),
    )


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
    if (
        "tags" in field_updates
        and isinstance(updated.get("tags"), list)
        and all(
            isinstance(item, str) and validate_tag_syntax(item) is None
            for item in updated["tags"]
        )
    ):
        updated["tags"] = clean_tags(updated["tags"])
    existing = validate_metadata(bundle, collection, fields, spec=spec, metadata_path=meta_path)
    problems = [
        problem
        for problem in validate_metadata(bundle, collection, updated, spec=spec, metadata_path=meta_path)
        if problem.get("severity") == "error"
        and (problem not in existing or problem["rule"].rsplit(".", 1)[-1] in field_updates)
    ]
    if problems:
        raise WriteError("validation_failed", "Record metadata failed validation", diagnostics=problems)

    locator = {
        "entry_id": entry.entry_id,
        "bundle": bundle,
        "record_path": summary_path,
        "metadata_path": meta_path,
    }
    return WritePlan(locator, {meta_path: render_metadata(updated)} if updated != fields else {})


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
