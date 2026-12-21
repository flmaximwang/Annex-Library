"""Catalog entry discovery for the Annex Library.

Every bundle in every collection enabled by the Library's schema 2
``config.json`` uses a fixed pair of files at the bundle root:

* ``metadata.json`` — structured catalog metadata (the single source of truth)
* ``summary.md`` — pure Markdown notes/summary (no YAML frontmatter)

Collection names, bundle directory layouts, classification handlers, kinds and
short ``entry_id`` templates all come from :mod:`annex_library.spec`
(``config.json``). There are no hardcoded collections and no built-in default
config. Only bundles with ``metadata.json`` are indexed (whitelist model;
attachment-only bundles and stray files are never synthesized into fake catalog
entries from filenames).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .classifications import get_classification
from .normalize import date_to_iso, normalize_doi, normalize_tag, normalize_text, parse_iso_date
from .spec import CatalogSpec, load_spec

CONFIG_NAME = "config.json"
METADATA_NAME = "metadata.json"
SUMMARY_NAME = "summary.md"

DOI_BUNDLE_PREFIX = "DOI-"
ISBN_BUNDLE_PREFIX = "ISBN-"
MISC_ID_RE = re.compile(r"^\d{8}T\d{6}\.\d{6}Z$")

# Top-level metadata keys with dedicated handling; every other key is copied
# verbatim into ``Entry.extra`` and indexed into ``entry_fields``.
_EXTRA_HANDLED = frozenset(
    {
        "title",
        "doi",
        "work_id",
        "version_type",
        "journal",
        "published",
        "captured",
        "tags",
        "authors",
        "sources",
        "metadata_path",
        "source",
        "url",
        "stage",
    }
)

_KNOWN_IDENTIFIER_KEYS = ("doi", "isbn", "id", "video_id", "pmid", "pmcid", "arxiv_id")

ATTACHMENT_ROLE_BY_SUFFIX = {
    ".pdf": "document",
    ".epub": "document",
    ".docx": "document",
    ".pptx": "document",
    ".azw3": "document",
    ".txt": "document",
    ".html": "document",
    ".mp4": "video",
    ".mkv": "video",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".avif": "image",
    ".tif": "image",
    ".tiff": "image",
    ".json": "sidecar",
    ".vtt": "sidecar",
    ".srt": "sidecar",
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class Attachment:
    path: str
    role: str
    annex_tracked: bool = False
    local_present: bool = True
    size: int | None = None
    revision: str = ""

    def as_dict(self, *, include_local: bool = True) -> dict:
        data = {
            "name": self.path.rsplit("/", 1)[-1],
            "path": self.path,
            "role": self.role,
            "annex_tracked": self.annex_tracked,
        }
        if self.size is not None:
            data["size"] = self.size
        if self.revision:
            data["revision"] = self.revision
        if include_local:
            data["local_content"] = "present" if self.local_present else "missing"
        return data


@dataclass
class Entry:
    """One catalog record anchored at ``<bundle>/metadata.json``."""

    entry_id: str
    collection: str
    kind: str | None
    bundle: str
    record_path: str | None
    revision: str
    revision_kind: str
    title: str
    title_source: str
    doi: str = ""
    work_id: str = ""
    version_type: str = ""
    journal: str = ""
    published: str | None = None
    captured: str | None = None
    captured_date: str | None = None
    tags: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    identifiers: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)
    fields: dict[str, object] = field(default_factory=dict)
    body: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def title_norm(self) -> str:
        return normalize_text(self.title)

    @property
    def authors_norm(self) -> str:
        return normalize_text(" ".join(self.authors))

    @property
    def doi_norm(self) -> str:
        return normalize_doi(self.doi)

    @property
    def tag_norms(self) -> list[str]:
        return [normalize_tag(tag) for tag in self.tags if normalize_tag(tag)]

    @property
    def body_norm(self) -> str:
        return normalize_text(self.body)

    @property
    def work_key(self) -> str:
        return self.work_id or self.entry_id

    def as_dict(self, *, include_local: bool = False) -> dict:
        data = {
            "id": self.entry_id,
            "collection": self.collection,
            "kind": self.kind,
            "bundle": self.bundle,
            "record_path": self.record_path,
            "revision": self.revision,
            "title": self.title,
            "work_id": self.work_key,
            "doi": self.doi,
            "version_type": self.version_type,
            "journal": self.journal,
            "published": self.published,
            "captured": self.captured,
            "tags": self.tags,
            "authors": self.authors,
            "identifiers": self.identifiers,
            "attachments": [a.as_dict(include_local=include_local) for a in self.attachments],
        }
        if self.warnings:
            data["warnings"] = self.warnings
        return data


# --------------------------------------------------------------------------- #
# Git plumbing
# --------------------------------------------------------------------------- #


def run_git(root: Path, *args: str, check: bool = True) -> bytes:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace').strip()}"
        )
    return proc.stdout


def head_revision(root: Path) -> str:
    try:
        return run_git(root, "rev-parse", "HEAD").decode().strip()
    except RuntimeError:
        return ""


def tracked_blobs(root: Path) -> dict[str, str]:
    """Return ``{path: blob sha}`` for every tracked file (no filesystem walk)."""
    raw = run_git(root, "ls-files", "-s", "-z")
    result: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, _, path = item.partition(b"\t")
        parts = meta.split(b" ")
        if len(parts) < 3:
            continue
        result[path.decode("utf-8", "surrogateescape")] = parts[1].decode()
    return result


def bundle_depth_for(collection: str, spec: CatalogSpec | None = None) -> int | None:
    """Return the expected segment count under ``<Collection>/`` for one bundle."""
    if spec is not None and (col := spec.collection(collection)) is not None:
        return col.bundle_depth
    return None


def catalog_scope(path: str, spec: CatalogSpec | None = None) -> str | None:
    if spec is None:
        return None
    parts = path.split("/")
    col_spec = spec.collection(parts[0])
    if col_spec is None:
        return None
    if get_classification(col_spec.classification).skip_path(path, col_spec):
        return None
    if len(parts) >= 1 + col_spec.bundle_depth:
        return "/".join(parts[: 1 + col_spec.bundle_depth])
    return None


def catalog_snapshot(root: Path, spec: CatalogSpec | None = None) -> tuple[dict[str, str], dict[str, tuple]]:
    """Identify index and worktree changes without reading attachment contents."""
    if spec is None:
        spec = load_spec(root)

    files = tracked_blobs(root)
    untracked = run_git(root, "ls-files", "--others", "--exclude-standard", "-z")
    for raw in untracked.split(b"\0"):
        path = raw.decode("utf-8", "surrogateescape")
        if not path:
            continue
        if path == CONFIG_NAME:
            files.setdefault(path, "")
            continue
        scope = catalog_scope(path, spec)
        if not scope:
            continue
        parts = path.split("/")
        depth = bundle_depth_for(parts[0], spec)
        if depth is not None and len(parts) == 2 + depth and parts[-1] in {METADATA_NAME, SUMMARY_NAME}:
            files.setdefault(path, "")

    live: dict[str, str] = {}
    signatures: dict[str, tuple] = {}
    for path, oid in files.items():
        if path != CONFIG_NAME and not catalog_scope(path, spec):
            continue
        full_path = root / path
        try:
            info = full_path.lstat()
        except FileNotFoundError:
            continue
        live[path] = oid
        target_present = full_path.exists() if stat.S_ISLNK(info.st_mode) else True
        signatures[path] = (
            oid,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            target_present,
        )
    return live, signatures


def annex_state(root: Path) -> tuple[set[str], set[str]]:
    """Return ``(present, absent)`` annex-tracked paths via git-annex itself."""
    present = set(
        run_git(root, "annex", "find", "--in=here", check=False)
        .decode("utf-8", "surrogateescape")
        .splitlines()
    )
    absent = set(
        run_git(root, "annex", "find", "--not", "--in=here", check=False)
        .decode("utf-8", "surrogateescape")
        .splitlines()
    )
    return present, absent


def annex_present_paths(root: Path, paths: Sequence[str]) -> set[str]:
    """Query availability for the requested annex paths in a single process."""
    if not paths:
        return set()
    payload = b"\0".join(os.fsencode(path) for path in paths) + b"\0"
    result = subprocess.run(
        ["git", "annex", "find", "--batch", "-z", "--in=here", "--format=present\\n"],
        cwd=root,
        input=payload,
        capture_output=True,
        check=True,
    )
    return {path for path, line in zip(paths, result.stdout.splitlines(), strict=True) if line == b"present"}


def annex_tracked_paths(root: Path, paths: Sequence[str]) -> set[str]:
    """Return the subset of ``paths`` that git-annex tracks."""
    if not paths:
        return set()
    payload = b"\0".join(path.encode("utf-8", "surrogateescape") for path in paths) + b"\0"
    raw = subprocess.run(
        ["git", "-C", str(root), "check-attr", "--stdin", "-z", "filter"],
        input=payload,
        capture_output=True,
    ).stdout
    parts = raw.split(b"\0")
    tracked: set[str] = set()
    for i in range(0, len(parts) - 2, 3):
        if parts[i + 1] == b"filter" and parts[i + 2] == b"annex":
            tracked.add(parts[i].decode("utf-8", "surrogateescape"))
    return tracked


def probe_local_present(full_path: Path) -> bool:
    """Filesystem probe for git-annex local content."""
    try:
        if full_path.is_symlink():
            return full_path.exists()
        info = full_path.stat()
    except OSError:
        return False
    if info.st_size < 4096:
        try:
            with full_path.open("rb") as handle:
                raw = handle.read(4096)
        except OSError:
            return False
        if raw.startswith(b"/annex/objects/"):
            return False
        trimmed = raw.rstrip(b"\r\n")
        if (
            trimmed
            and b"\n" not in trimmed
            and b"\r" not in trimmed
            and b"\x00" not in trimmed
            and trimmed.startswith((b"../", b".git/annex/objects/"))
            and b".git/annex/objects/" in trimmed
        ):
            target = trimmed.decode("utf-8", "surrogateescape")
            return (full_path.parent / target).exists()
    return True


def blob_sha_of_file(path: Path) -> str:
    """Compute a Git blob SHA from worktree bytes without invoking git."""
    data = path.read_bytes()
    sha = hashlib.sha1(b"blob %d\0" % len(data))
    sha.update(data)
    return sha.hexdigest()


# --------------------------------------------------------------------------- #
# Scalar helpers
# --------------------------------------------------------------------------- #


def as_list(value: object) -> list[str]:
    """Coerce a metadata value into a list of non-empty strings."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def as_str(value: object) -> str:
    if value is None or isinstance(value, (bool, list, dict)):
        return ""
    return str(value).strip()


def doi_from_bundle(bundle: str) -> str:
    return bundle[len(DOI_BUNDLE_PREFIX) :] if bundle.startswith(DOI_BUNDLE_PREFIX) else bundle


def isbn_from_bundle(bundle: str) -> str:
    return bundle[len(ISBN_BUNDLE_PREFIX) :] if bundle.startswith(ISBN_BUNDLE_PREFIX) else bundle


def attachment_role(name: str) -> str:
    return ATTACHMENT_ROLE_BY_SUFFIX.get(Path(name).suffix.lower(), "file")


# --------------------------------------------------------------------------- #
# Scanner
# --------------------------------------------------------------------------- #


@dataclass
class ScanResult:
    entries: list[Entry]
    diagnostics: list[dict]
    revision: str
    tracked_count: int


class Scanner:
    """Turn one Library checkout into catalog entries using ``metadata.json``."""

    def __init__(
        self,
        root: Path,
        *,
        annex_present: set[str] | None = None,
        annex_absent: set[str] | None = None,
        annex_tracked: set[str] | None = None,
        spec: CatalogSpec | None = None,
    ) -> None:
        self.root = root
        self.annex_present = annex_present
        self.annex_absent = annex_absent
        self._annex_tracked = annex_tracked
        self._spec = spec
        self._revision_cache: dict[str, str] = {}

    def _effective_spec(self) -> CatalogSpec:
        if self._spec is not None:
            return self._spec
        self._spec = load_spec(self.root)
        return self._spec

    def scan(self, tracked_map: dict[str, str] | None = None) -> ScanResult:
        spec = self._effective_spec()
        if tracked_map is None:
            tracked_map, _ = catalog_snapshot(self.root, spec=spec)
        tracked = sorted(tracked_map)
        if self._annex_tracked is None:
            self._annex_tracked = annex_tracked_paths(self.root, tracked)

        entries: list[Entry] = []
        diagnostics: list[dict] = []
        seen_ids: set[str] = set()

        for collection in spec.collections:
            col_entries, col_diags = self._scan_collection(collection, tracked, tracked_map, spec)
            for entry in col_entries:
                if entry.entry_id in seen_ids:
                    entry.warnings.append(
                        f"duplicate entry_id {entry.entry_id!r}; disambiguated in index"
                    )
                    entry.entry_id = f"{entry.entry_id}#{entry.bundle}"
                seen_ids.add(entry.entry_id)
                entries.append(entry)
            diagnostics.extend(col_diags)

        return ScanResult(
            entries=entries,
            diagnostics=diagnostics,
            revision=head_revision(self.root),
            tracked_count=len(tracked),
        )

    def _scan_collection(
        self,
        collection: str,
        tracked: Sequence[str],
        tracked_map: dict[str, str],
        spec: CatalogSpec,
    ) -> tuple[list[Entry], list[dict]]:
        col_spec = spec.collection(collection)
        if col_spec is None:
            return [], []
        classification = get_classification(col_spec.classification)
        depth = bundle_depth_for(collection, spec) or 1
        bundles: dict[str, list[str]] = {}
        shallow_paths: list[str] = []

        for path in tracked:
            parts = path.split("/")
            if parts[0] != collection:
                continue
            if classification.skip_path(path, col_spec):
                continue
            if len(parts) < 2 + depth:
                shallow_paths.append(path)
                continue
            bundle = "/".join(parts[: 1 + depth])
            bundles.setdefault(bundle, []).append(path)

        entries: list[Entry] = []
        diagnostics: list[dict] = []

        for path in shallow_paths:
            diagnostics.append(
                {
                    "path": path,
                    "severity": "error",
                    "message": (
                        f"Path is outside any {collection} bundle "
                        f"(expected {depth + 1} directory levels before files)"
                    ),
                }
            )

        for bundle in sorted(bundles):
            files = bundles[bundle]
            meta_path = f"{bundle}/{METADATA_NAME}"
            summary_path = f"{bundle}/{SUMMARY_NAME}"
            has_meta = meta_path in tracked_map
            has_summary = summary_path in tracked_map

            if not has_meta and not has_summary:
                diagnostics.append(
                    {
                        "path": bundle,
                        "severity": "error",
                        "message": f"Bundle is missing {METADATA_NAME} and {SUMMARY_NAME}",
                    }
                )
                continue
            if not has_meta:
                diagnostics.append(
                    {
                        "path": bundle,
                        "severity": "error",
                        "message": f"Bundle has {SUMMARY_NAME} without {METADATA_NAME}",
                    }
                )
                continue
            if not has_summary:
                diagnostics.append(
                    {
                        "path": bundle,
                        "severity": "error",
                        "message": f"Bundle is missing {SUMMARY_NAME}",
                    }
                )

            entry, parse_diag = self._build_entry(
                collection=collection,
                bundle=bundle,
                meta_path=meta_path,
                summary_path=summary_path if has_summary else None,
                files=files,
                tracked_map=tracked_map,
                spec=spec,
            )
            if parse_diag is not None:
                diagnostics.append(parse_diag)
            if entry is not None:
                if not has_summary:
                    entry.warnings.append(f"missing {SUMMARY_NAME}")
                entries.append(entry)

        return entries, diagnostics

    def _build_entry(
        self,
        *,
        collection: str,
        bundle: str,
        meta_path: str,
        summary_path: str | None,
        files: Sequence[str],
        tracked_map: dict[str, str],
        spec: CatalogSpec,
    ) -> tuple[Entry | None, dict | None]:
        raw_text, read_error = self._read(meta_path)
        if read_error:
            return None, {"path": meta_path, "severity": "error", "message": read_error}
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return (
                None,
                {
                    "path": meta_path,
                    "severity": "error",
                    "message": f"invalid JSON in {METADATA_NAME}: {exc.msg}",
                },
            )
        if not isinstance(loaded, dict):
            return (
                None,
                {
                    "path": meta_path,
                    "severity": "error",
                    "message": f"{METADATA_NAME} must be a JSON object",
                },
            )

        col_spec = spec.collection(collection)
        short_id = ""
        if col_spec is not None:
            try:
                short_id = col_spec.render_entry_id(loaded)
            except ValueError:
                short_id = ""
        if not short_id:
            short_id = bundle.split("/")[1] if "/" in bundle else bundle

        warnings: list[str] = []
        title = as_str(loaded.get("title")) or short_id
        title_source = "metadata" if as_str(loaded.get("title")) else "entry_id"

        captured = as_str(loaded.get("captured")) or None
        captured_date = date_to_iso(parse_iso_date(loaded.get("captured")))
        if not captured_date:
            warnings.append("no parsable captured date; date-range filters skip this entry")

        published = as_str(loaded.get("published")) or None
        id_keys = list(_KNOWN_IDENTIFIER_KEYS)
        if col_spec is not None and col_spec.id_field and col_spec.id_field not in id_keys:
            id_keys.append(col_spec.id_field)
        identifiers: dict[str, str] = {}
        for key in id_keys:
            val = as_str(loaded.get(key))
            if val:
                identifiers[key] = val

        extra: dict[str, object] = {
            "metadata_path": meta_path,
            "source": as_str(loaded.get("source")),
            "url": as_str(loaded.get("url")),
            "stage": as_str(loaded.get("stage")),
        }
        if isinstance(loaded.get("sources"), dict) and loaded["sources"]:
            extra["sources"] = sorted(str(k) for k in loaded["sources"])
        for key, value in loaded.items():
            if key in _EXTRA_HANDLED:
                continue
            if value is None or value == "":
                continue
            if isinstance(value, (list, dict, tuple)) and not value:
                continue
            extra[key] = value

        fields = {key: value for key, value in loaded.items() if key != "sources"}

        body = ""
        if summary_path is not None:
            raw_body, body_error = self._read(summary_path)
            if not body_error:
                body = raw_body

        exclude = {meta_path}
        if summary_path is not None:
            exclude.add(summary_path)

        return (
            Entry(
                entry_id=short_id,
                collection=collection,
                kind=col_spec.kind if col_spec is not None else None,
                bundle=bundle,
                record_path=summary_path,
                revision=self._record_revision(meta_path, tracked_map),
                revision_kind="metadata",
                title=title,
                title_source=title_source,
                doi=as_str(loaded.get("doi")),
                work_id=as_str(loaded.get("work_id")),
                version_type=as_str(loaded.get("version_type")),
                journal=as_str(loaded.get("journal")) or as_str(loaded.get("publisher")),
                published=published,
                captured=captured,
                captured_date=captured_date,
                tags=as_list(loaded.get("tags")),
                authors=as_list(loaded.get("authors")),
                identifiers=identifiers,
                extra=extra,
                fields=fields,
                body=body,
                attachments=self._attachments(files, exclude=exclude),
                warnings=warnings,
            ),
            None,
        )

    def _read(self, rel_path: str) -> tuple[str, str | None]:
        path = self.root / rel_path
        try:
            if not path.resolve().is_relative_to(self.root.resolve()) or not stat.S_ISREG(path.lstat().st_mode):
                return "", "cannot read file: expected a regular file within the Library"
            return path.read_text(encoding="utf-8"), None
        except UnicodeError:
            return "", "cannot read file: invalid UTF-8"
        except (OSError, RuntimeError) as exc:
            return "", f"cannot read file: {exc}"

    def _record_revision(self, rel_path: str, tracked_map: dict[str, str]) -> str:
        """Content revision of ``metadata.json``: the worktree Git blob SHA."""
        cached = self._revision_cache.get(rel_path)
        if cached is not None:
            return cached
        try:
            path = self.root / rel_path
            if not path.resolve().is_relative_to(self.root.resolve()) or not stat.S_ISREG(path.lstat().st_mode):
                return tracked_map.get(rel_path, "")
            revision = blob_sha_of_file(path)
        except (OSError, RuntimeError):
            revision = tracked_map.get(rel_path, "")
        self._revision_cache[rel_path] = revision
        return revision

    def _attachments(
        self,
        files: Sequence[str],
        *,
        exclude: set[str] | None = None,
    ) -> list[Attachment]:
        result: list[Attachment] = []
        for path in files:
            if exclude and path in exclude:
                continue
            name = path.rsplit("/", 1)[-1]
            role = attachment_role(name)
            annex_tracked = path in (self._annex_tracked or ())
            present = self._local_present(path)
            size = None
            if present:
                try:
                    size = (self.root / path).stat().st_size
                except OSError:
                    size = None
            result.append(
                Attachment(
                    path=path,
                    role=role,
                    annex_tracked=annex_tracked,
                    local_present=present,
                    size=size,
                    revision=self._revision_cache.get(path) or "",
                )
            )
        return result

    def _local_present(self, rel_path: str) -> bool:
        if self.annex_absent is not None and rel_path in self.annex_absent:
            return False
        if self.annex_present is not None and rel_path in self.annex_present:
            return True
        return probe_local_present(self.root / rel_path)
