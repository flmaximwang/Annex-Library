"""Rebuildable SQLite index for the Annex Library catalog.

The index is a *cache*: it lives outside the checkout, it can be deleted at any
time, and a rebuild from the checkout must produce equivalent query results
(``tests/test_search.py::test_delete_and_rebuild_is_equivalent`` asserts this).

Schema notes
------------
* ``entries`` keeps one row per catalog record (in any collection enabled by
  ``config.json``) or attachment-only bundle, with normalised columns for every
  search predicate (``doi_norm``, ``title_norm``, ``authors_norm``,
  ``tags_norm``, ``captured_date``).
* ``entry_tags`` holds one row per tag so exact-tag AND queries are a
  ``EXISTS`` per tag instead of a scan of the JSON column.
* ``entry_fields`` holds one normalised row per top-level metadata scalar (or
  list element) and per scalar sub-field of nested objects and object arrays
  under dotted keys (``field.subkey``), so ``fields`` filters are an indexed
  ``EXISTS`` per key/value pair; matching is NFKC/case-insensitive but keeps
  punctuation intact.
* ``entry_gps`` holds one row per WGS-84 coordinate pair found anywhere in a
  record's metadata: top-level ``lat``/``lon``, a nested object with
  ``lat``/``lon``, or any object array whose items carry ``lat``/``lon``. GPS
  ``bbox`` / ``near`` + ``radius_km`` search is an indexed ``EXISTS`` plus an
  exact Haversine predicate; the originating field name and item position are
  kept so the source of a coordinate can be inspected.
* ``attachments`` keeps the full tracked file list per bundle, which is why
  tracked attachments with an annex *placeholder* can still be reported.
* Search uses deterministic SQL predicates (exact DOI, term AND, inclusive date
  range, exact tags) so ranking is stable; there is no full-text index, because
  normalised ``LIKE`` predicates over ~2.3k rows are already sub-millisecond and
  an FTS copy would only add a second thing to keep in sync.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

from .catalog import (
    Attachment,
    ScanResult,
    Scanner,
    catalog_scope,
    catalog_snapshot,
    head_revision,
)
from ._locking import exclusive_file_lock
from .normalize import clean_tag, normalize_doi, normalize_tag, normalize_text, validate_tag_syntax
from .spec import load_spec

SCHEMA_VERSION = 7

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    entry_id TEXT NOT NULL UNIQUE,
    collection TEXT NOT NULL,
    kind TEXT,
    bundle TEXT NOT NULL,
    record_path TEXT,
    revision TEXT NOT NULL,
    revision_kind TEXT NOT NULL,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    title_source TEXT NOT NULL,
    doi TEXT NOT NULL,
    doi_norm TEXT NOT NULL,
    work_id TEXT NOT NULL,
    version_type TEXT NOT NULL,
    journal TEXT NOT NULL,
    journal_norm TEXT NOT NULL,
    published TEXT,
    captured TEXT,
    captured_date TEXT,
    tags_json TEXT NOT NULL,
    tags_norm TEXT NOT NULL,
    authors_json TEXT NOT NULL,
    authors_norm TEXT NOT NULL,
    identifiers_json TEXT NOT NULL,
    extra_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL,
    body_norm TEXT NOT NULL DEFAULT '',
    searchable INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS entry_tags (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    tag_norm TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (entry_id, tag_norm)
);
CREATE INDEX IF NOT EXISTS entry_tags_tag ON entry_tags(tag_norm);

CREATE TABLE IF NOT EXISTS entry_fields (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    field_key TEXT NOT NULL,
    value_norm TEXT NOT NULL,
    value_num REAL
);
CREATE INDEX IF NOT EXISTS entry_fields_kv ON entry_fields(field_key, value_norm);
CREATE INDEX IF NOT EXISTS entry_fields_key_num ON entry_fields(field_key, value_num);
CREATE INDEX IF NOT EXISTS entry_fields_entry ON entry_fields(entry_id);

CREATE TABLE IF NOT EXISTS entry_gps (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    position INTEGER NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    alt_m REAL
);
CREATE INDEX IF NOT EXISTS entry_gps_lat_lon ON entry_gps(lat, lon);
CREATE INDEX IF NOT EXISTS entry_gps_entry ON entry_gps(entry_id);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    entry_pk INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    annex_tracked INTEGER NOT NULL DEFAULT 0,
    local_present INTEGER NOT NULL DEFAULT 1,
    size INTEGER,
    UNIQUE (entry_pk, path)
);
CREATE INDEX IF NOT EXISTS attachments_path ON attachments(path);

CREATE TABLE IF NOT EXISTS diagnostics (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS entries_doi ON entries(doi_norm);
CREATE INDEX IF NOT EXISTS entries_captured ON entries(captured_date);
CREATE INDEX IF NOT EXISTS entries_collection ON entries(collection, kind);
CREATE INDEX IF NOT EXISTS entries_work ON entries(work_id);

"""


def _schema_statements() -> list[str]:
    """Return the schema DDL; PRAGMAs are applied separately."""
    statements = []
    for statement in SCHEMA.split(";"):
        statement = statement.strip()
        if statement and not statement.upper().startswith("PRAGMA"):
            statements.append(statement)
    return statements


def _is_corrupt(exc: sqlite3.DatabaseError) -> bool:
    message = str(exc).lower()
    return "malformed" in message or "not a database" in message


EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS-84 points.

    Registered as a deterministic SQLite function so GPS radius predicates and
    nearest-first ordering are exact while the bounding-box ``EXISTS`` prefilter
    stays indexable.
    """
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def snapshot_digest(signatures: dict[str, tuple], revision: str) -> str:
    """Fingerprint the catalog snapshot an index was built from.

    ``signatures`` covers the Git blob id plus stat data of every catalog file,
    so the digest changes on commits, worktree edits and untracked glances. It
    is stored in ``meta`` and lets a new process prove an existing index is
    still current instead of rebuilding it.
    """
    digest = hashlib.sha256(revision.encode("utf-8", "surrogateescape"))
    for path in sorted(signatures):
        digest.update(b"\0")
        digest.update(path.encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        digest.update(repr(signatures[path]).encode("ascii"))
    return digest.hexdigest()


_INDEX_LOCKS: dict[str, threading.RLock] = {}
_INDEX_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.RLock:
    key = str(path.absolute())
    with _INDEX_LOCKS_GUARD:
        lock = _INDEX_LOCKS.get(key)
        if lock is None:
            lock = _INDEX_LOCKS[key] = threading.RLock()
        return lock


@contextmanager
def index_lock(path: Path) -> Iterator[None]:
    """Serialize index writers across processes *and* threads.

    ``writes.py`` already takes an exclusive file lock on the write lock file;
    index writers take the same kind of lock on ``<index>.lock`` so simultaneous
    CLI rebuilds cannot interleave. The per-path thread lock in front of the
    file lock matters because two OS file locks on separate descriptors of the
    same file in one process would deadlock each other.
    """
    with _thread_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(str(path) + ".lock")
        with lock_path.open("a+b") as handle:
            with exclusive_file_lock(handle):
                yield


@dataclass
class IndexStats:
    entries: int
    attachments: int
    diagnostics: int
    duration_ms: float
    revision: str


class Index:
    """Owns the SQLite file and the build/refresh lifecycle."""

    def __init__(self, path: Path, library_root: Path) -> None:
        self.path = path
        self.library_root = library_root
        self._conn: sqlite3.Connection | None = None
        self._conn_lock = threading.RLock()

    # -- connection -------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        with self._conn_lock:
            if self._conn is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    str(self.path), timeout=30.0, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=30000")
                conn.create_function("haversine_km", 4, haversine_km, deterministic=True)
                self._conn = conn
            return self._conn

    def close(self) -> None:
        with self._conn_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        with self._conn_lock:
            yield self.conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._conn_lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # -- lifecycle --------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    def meta(self, key: str) -> str | None:
        try:
            with self.reading() as conn:
                row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return row[0] if row else None

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        """Hold the cross-process lock that serializes index writers."""
        with index_lock(self.path):
            yield

    def fresh_stats(self, digest: str, revision: str) -> IndexStats | None:
        """Return stats when the existing index matches this catalog snapshot.

        Read-only and cheap: callers use it (under :meth:`write_lock`) to adopt
        an index another process has just built instead of rebuilding it.
        """
        if not self.exists():
            return None
        try:
            with self.reading() as conn:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error:
            return None
        if meta.get("schema_version") != str(SCHEMA_VERSION):
            return None
        if meta.get("library_root") != str(self.library_root):
            return None
        if meta.get("library_revision") != revision:
            return None
        if meta.get("snapshot_digest") != digest:
            return None
        try:
            return IndexStats(
                entries=int(meta["entry_count"]),
                attachments=int(meta["attachment_count"]),
                diagnostics=int(meta["diagnostic_count"]),
                duration_ms=0.0,
                revision=revision,
            )
        except (KeyError, ValueError):
            return None

    def build(
        self,
        *,
        files: dict[str, str] | None = None,
        signatures: dict[str, tuple] | None = None,
        revision: str | None = None,
        digest: str | None = None,
    ) -> IndexStats:
        """Rebuild the index in place under the cross-process lock.

        The rewrite is one SQLite transaction, so a crash leaves the previous
        index intact and WAL readers keep their snapshot while it runs. An
        in-place rewrite (rather than swapping in a temporary file) means a
        long-lived MCP process keeps a valid database handle across rebuilds.
        """
        with self.write_lock():
            return self._build(
                files=files, signatures=signatures, revision=revision, digest=digest
            )

    def _build(
        self,
        *,
        files: dict[str, str] | None = None,
        signatures: dict[str, tuple] | None = None,
        revision: str | None = None,
        digest: str | None = None,
    ) -> IndexStats:
        """Rebuild without taking the lock; callers must hold :meth:`write_lock`."""
        started = time.perf_counter()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if signatures is None:
            files, signatures = catalog_snapshot(self.library_root)
        if revision is None:
            revision = head_revision(self.library_root)
        if digest is None:
            digest = snapshot_digest(signatures, revision)
        scan = Scanner(self.library_root).scan(files)
        counts = self._rewrite(scan, revision, digest)
        return IndexStats(
            entries=counts[0],
            attachments=counts[1],
            diagnostics=counts[2],
            duration_ms=(time.perf_counter() - started) * 1000,
            revision=revision,
        )

    def _rewrite(
        self, scan: ScanResult, revision: str, digest: str, *, retry: bool = True
    ) -> tuple[int, int, int]:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("BEGIN IMMEDIATE")
            for table in (
                "entries",
                "entry_tags",
                "entry_fields",
                "entry_gps",
                "entry_observations",
                "attachments",
                "diagnostics",
                "meta",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            for statement in _schema_statements():
                conn.execute(statement)
            counts = _populate(conn, scan)
            meta = {
                "schema_version": str(SCHEMA_VERSION),
                "library_root": str(self.library_root),
                "library_revision": revision,
                "snapshot_digest": digest,
                "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "entry_count": str(counts[0]),
                "attachment_count": str(counts[1]),
                "diagnostic_count": str(counts[2]),
                "local_state": "probe",
            }
            conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", meta.items())
            conn.execute("COMMIT")
            return counts
        except sqlite3.DatabaseError as exc:
            if not retry or not _is_corrupt(exc):
                raise
            # A malformed cache cannot be repaired: close it, drop the file and
            # rebuild. Closing first matters because the recursive build creates
            # a new file at the same path.
            conn.close()
            self.close()
            for suffix in ("", "-wal", "-shm"):
                Path(str(self.path) + suffix).unlink(missing_ok=True)
            return self._rewrite(scan, revision, digest, retry=False)
        finally:
            conn.close()

    def refresh(
        self,
        files: dict[str, str],
        scopes: set[str],
        revision: str,
        *,
        digest: str | None = None,
    ) -> IndexStats:
        """Refresh changed bundles under the cross-process lock."""
        with self.write_lock():
            return self._refresh(files, scopes, revision, digest=digest)

    def _refresh(
        self,
        files: dict[str, str],
        scopes: set[str],
        revision: str,
        *,
        digest: str | None = None,
    ) -> IndexStats:
        """Publish only changed bundles for the configured collections."""
        started = time.perf_counter()
        spec = load_spec(self.library_root)
        if digest is None:
            _, signatures = catalog_snapshot(self.library_root, spec=spec)
            digest = snapshot_digest(signatures, revision)
        selected = {
            path: oid for path, oid in files.items()
            if catalog_scope(path, spec=spec) in scopes
        }
        scan = Scanner(self.library_root, spec=spec).scan(selected)
        with self.transaction() as conn:
            for scope in sorted(scopes):
                conn.execute("DELETE FROM entries WHERE bundle = ? OR record_path = ?", (scope, scope))
                conn.execute("DELETE FROM diagnostics WHERE path = ?", (scope,))
            _populate(conn, scan)
            counts = tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                           for table in ("entries", "attachments", "diagnostics"))
            meta = {
                "library_revision": revision,
                "snapshot_digest": digest,
                "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "entry_count": str(counts[0]),
                "attachment_count": str(counts[1]),
                "diagnostic_count": str(counts[2]),
            }
            conn.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", meta.items())
        return IndexStats(*counts, (time.perf_counter() - started) * 1000, revision)

    def ensure(self) -> IndexStats | None:
        """Build the index when missing or built for a different checkout."""
        if not self.exists():
            return self.build()
        if self.meta("schema_version") != str(SCHEMA_VERSION):
            return self.build()
        if self.meta("library_root") != str(self.library_root):
            return self.build()
        return None


def _populate(conn: sqlite3.Connection, scan: ScanResult) -> tuple[int, int, int]:
    entry_rows: list[tuple] = []
    tag_rows: list[tuple] = []
    field_rows: list[tuple] = []
    gps_rows: list[tuple] = []
    attachment_rows: list[tuple] = []

    first_pk = conn.execute("SELECT coalesce(max(id), 0) + 1 FROM entries").fetchone()[0]
    for index, entry in enumerate(scan.entries, start=first_pk):
        doi_norm = entry.doi_norm
        entry_rows.append(
            (
                index,
                entry.entry_id,
                entry.collection,
                entry.kind,
                entry.bundle,
                entry.record_path,
                entry.revision,
                entry.revision_kind,
                entry.title,
                entry.title_norm,
                entry.title_source,
                entry.doi,
                doi_norm,
                entry.work_id,
                entry.version_type,
                entry.journal,
                normalize_text(entry.journal),
                entry.published,
                entry.captured,
                entry.captured_date,
                json.dumps(entry.tags, ensure_ascii=False),
                "|".join(entry.tag_norms),
                json.dumps(entry.authors, ensure_ascii=False),
                entry.authors_norm,
                json.dumps(entry.identifiers, ensure_ascii=False, sort_keys=True),
                json.dumps(entry.extra, ensure_ascii=False, sort_keys=True),
                json.dumps(entry.warnings, ensure_ascii=False),
                entry.body_norm,
                1,
            )
        )
        for position, tag in enumerate(entry.tag_norms):
            tag_rows.append((index, tag, position))
        seen_fields: set[tuple[str, str]] = set()

        def add_field(key_norm: str, item: object) -> None:
            val_norm = normalize_field_value(item)
            if not val_norm:
                return
            pair = (key_norm, val_norm)
            if pair in seen_fields:
                return
            seen_fields.add(pair)
            field_rows.append((index, key_norm, val_norm, _field_value_num(item)))

        def add_sub_fields(container: dict, prefix: str) -> None:
            """Index scalar (and scalar-list) values of a nested object under dotted keys."""
            for sub_name, sub_value in container.items():
                if sub_value is None:
                    continue
                if isinstance(sub_value, dict):
                    continue
                if isinstance(sub_value, (list, tuple)):
                    sub_items: list[object] = [
                        element
                        for element in sub_value
                        if element is not None
                        and not isinstance(element, (dict, list, tuple))
                    ]
                else:
                    sub_items = [sub_value]
                sub_key_norm = normalize_field_key(sub_name)
                if not sub_key_norm:
                    continue
                dotted = f"{prefix}.{sub_key_norm}"
                for element in sub_items:
                    add_field(dotted, element)

        for field_name, value in entry.fields.items():
            key_norm = normalize_field_key(field_name)
            if not key_norm or value is None:
                continue
            if isinstance(value, dict):
                add_sub_fields(value, key_norm)
            elif isinstance(value, (list, tuple)):
                items: list[object] = [
                    item
                    for item in value
                    if item is not None and not isinstance(item, (dict, list, tuple))
                ]
                for item in items:
                    add_field(key_norm, item)
                for element in value:
                    if isinstance(element, dict):
                        add_sub_fields(element, key_norm)
            else:
                add_field(key_norm, value)
        seen_gps: set[tuple[str, int]] = set()
        for field_name, position, lat, lon, alt_m in _extract_gps_points(entry.fields):
            key = (field_name, position)
            if key in seen_gps:
                continue
            seen_gps.add(key)
            gps_rows.append((index, field_name, position, lat, lon, alt_m))
        for attachment in entry.attachments:
            attachment_rows.append(
                (
                    index,
                    attachment.path,
                    attachment.path.rsplit("/", 1)[-1],
                    attachment.role,
                    int(attachment.annex_tracked),
                    int(attachment.local_present),
                    attachment.size,
                )
            )
        identifiers_text = " ".join(
            f"{key} {value}" for key, value in sorted(entry.identifiers.items())
        )

    conn.executemany(
        "INSERT INTO entries VALUES (" + ",".join("?" * 29) + ")",
        entry_rows,
    )
    conn.executemany("INSERT OR IGNORE INTO entry_tags VALUES (?, ?, ?)", tag_rows)
    conn.executemany(
        "INSERT INTO entry_fields(entry_id, field_key, value_norm, value_num) "
        "VALUES (?, ?, ?, ?)",
        field_rows,
    )
    conn.executemany(
        "INSERT INTO entry_gps(entry_id, field, position, lat, lon, alt_m) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        gps_rows,
    )
    conn.executemany("INSERT INTO attachments VALUES (NULL, ?, ?, ?, ?, ?, ?, ?)", attachment_rows)
    conn.executemany(
        "INSERT INTO diagnostics(path, severity, message) VALUES (?, ?, ?)",
        [(d["path"], d["severity"], d["message"]) for d in scan.diagnostics],
    )
    return len(entry_rows), len(attachment_rows), len(scan.diagnostics)


def _gps_number(value: object) -> float | None:
    """Return a finite float for a non-bool numeric coordinate component."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_gps_dict(obj: dict) -> tuple[float, float, float | None] | None:
    """Parse a WGS-84 coordinate dict with ``lat``/``lon`` (and optional ``alt_m``).

    Returns ``None`` unless both coordinates are finite numbers within range;
    booleans and numeric strings are ignored.
    """
    lat = _gps_number(obj.get("lat"))
    lon = _gps_number(obj.get("lon"))
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return (lat, lon, _gps_number(obj.get("alt_m")))


def _extract_gps_points(
    fields: dict[str, object],
) -> list[tuple[str, int, float, float, float | None]]:
    """Return GPS coordinates found anywhere in one record's metadata.

    Each tuple is ``(field, position, lat, lon, alt_m)`` where ``field`` is the
    normalised top-level metadata key (``""`` for top-level coordinates) and
    ``position`` is the list index (``-1`` when the coordinates live directly
    in a top-level object). ``sources`` is skipped, matching ``entry.fields``.
    """
    points: list[tuple[str, int, float, float, float | None]] = []
    top = _parse_gps_dict(fields)
    if top is not None:
        points.append(("", -1, top[0], top[1], top[2]))
    for field_name, value in fields.items():
        if field_name == "sources":
            continue
        key_norm = normalize_field_key(field_name)
        if not key_norm:
            continue
        if isinstance(value, dict):
            parsed = _parse_gps_dict(value)
            if parsed is not None:
                points.append((key_norm, -1, parsed[0], parsed[1], parsed[2]))
        elif isinstance(value, (list, tuple)):
            for position, item in enumerate(value):
                if not isinstance(item, dict):
                    continue
                parsed = _parse_gps_dict(item)
                if parsed is not None:
                    points.append((key_norm, position, parsed[0], parsed[1], parsed[2]))
    return points


# --------------------------------------------------------------------------- #
# Query layer
# --------------------------------------------------------------------------- #


# Identifiers have no normalised column: the JSON blob is compared as text so
# that an ISBN matches regardless of where its hyphens fall. ``json.dumps``
# writes ``{"isbn": "978-0-306-40615-7"}`` (sorted keys, default separators),
# so upper-casing the blob and dropping spaces and hyphens leaves
# ``{"ISBN":"9780306406157"}``; quoting the value in the LIKE pattern keeps it
# a whole-value match, so a suffixed identifier such as
# ``ISBN-978-0-12-227410-7-C5XKA6VZ`` does not match the bare ISBN. The
# tradeoff is a per-row scan of ``identifiers_json`` instead of an indexed
# lookup, which is fine at catalog scale (a few thousand entries); a generated
# normalised identifier table would be the fix if that ever changes.
_IDENTIFIERS_NORM = "REPLACE(REPLACE(UPPER(idx.identifiers_json), '-', ''), ' ', '')"
# The stored value is compared literally: escape LIKE's own wildcards because
# identifiers do contain them (DOIs carry ``_``, e.g. ``10.1002_smll...``).
_IDENTIFIERS_MATCH = f"{_IDENTIFIERS_NORM} LIKE ? ESCAPE '\\'"

# Built-in metadata columns already have dedicated search predicates (or are
# identifiers); free-text matching over ``entry_fields`` targets custom fields.
_TEXT_FIELD_EXCLUDED = (
    "title",
    "doi",
    "isbn",
    "id",
    "video_id",
    "pmid",
    "pmcid",
    "arxiv_id",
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
)
_TEXT_FIELD_EXCLUDED_SQL = ",".join(f"'{key}'" for key in _TEXT_FIELD_EXCLUDED)


def normalize_identifier(value: str) -> str:
    """Return the hyphen/space-insensitive form used to match identifiers."""
    return re.sub(r"[\s-]+", "", str(value)).upper()


def normalize_field_key(key: str) -> str:
    """Normalise a metadata field name for exact key matching."""
    return unicodedata.normalize("NFKC", key).strip().casefold()


def normalize_field_value(value: object) -> str:
    """Normalise a scalar metadata value without stripping punctuation."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return unicodedata.normalize("NFKC", str(value)).strip().casefold()


_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_RANGE_SQL = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
FIELD_FILTER_OPERATORS = frozenset({"eq", "contains", "gt", "gte", "lt", "lte"})


class FieldFilterError(ValueError):
    """Raised when a ``fields`` filter value or operator is invalid."""


def _field_value_num(value: object) -> float | None:
    """Return a finite numeric value for indexing, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        text = value.strip()
        if not text or _DECIMAL_RE.fullmatch(text) is None:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _scalar_operand(value: object, operator: str) -> str:
    """Normalise one scalar operand for ``eq`` or ``contains``."""
    if isinstance(value, bool):
        return normalize_field_value(value)
    if isinstance(value, (int, float)):
        if _field_value_num(value) is None:
            raise FieldFilterError(f"{operator!r} value must be finite")
        return normalize_field_value(value)
    if isinstance(value, str):
        normalized = normalize_field_value(value)
        if not normalized:
            raise FieldFilterError(f"{operator!r} value must be a nonempty string")
        return normalized
    raise FieldFilterError(
        f"{operator!r} value must be a string, number, or boolean"
    )


def _range_operand(operator: str, value: object) -> tuple[str, object]:
    """Return the SQL predicate and parameter for one range operator."""
    sql_op = _RANGE_SQL[operator]
    if isinstance(value, bool):
        raise FieldFilterError(f"{operator!r} value must not be a boolean")
    if isinstance(value, (int, float)):
        number = _field_value_num(value)
        if number is None:
            raise FieldFilterError(f"{operator!r} value must be finite")
        return (f"f.value_num IS NOT NULL AND f.value_num {sql_op} ?", number)
    if isinstance(value, str):
        normalized = normalize_field_value(value)
        if not normalized:
            raise FieldFilterError(f"{operator!r} value must be a nonempty string")
        return (f"f.value_norm {sql_op} ?", normalized)
    raise FieldFilterError(
        f"{operator!r} value must be a finite number or nonempty string"
    )


def _field_filter_parts(value: object) -> tuple[list[str], list[object]]:
    """Validate one ``fields`` value and return SQL conditions plus parameters."""
    if isinstance(value, dict):
        if not value:
            raise FieldFilterError("operator object must not be empty")
        conditions: list[str] = []
        params: list[object] = []
        for operator, operand in value.items():
            if not isinstance(operator, str) or operator not in FIELD_FILTER_OPERATORS:
                raise FieldFilterError(f"unsupported field operator {operator!r}")
            if operator == "eq":
                conditions.append("f.value_norm = ?")
                params.append(_scalar_operand(operand, operator))
            elif operator == "contains":
                normalized = _scalar_operand(operand, operator)
                conditions.append("f.value_norm LIKE ? ESCAPE '\\'")
                params.append(f"%{_like_literal(normalized)}%")
            else:
                condition, param = _range_operand(operator, operand)
                conditions.append(condition)
                params.append(param)
        return conditions, params
    return ["f.value_norm = ?"], [normalize_field_value(value)]


def validate_field_filter(value: object) -> None:
    """Raise :class:`FieldFilterError` when ``value`` is not a valid filter."""
    if isinstance(value, dict):
        _field_filter_parts(value)
        return
    if isinstance(value, (bool, int, float)):
        return
    if isinstance(value, str):
        if not value.strip():
            raise FieldFilterError("value must be a nonempty string")
        return
    raise FieldFilterError("value must be a string, number, or boolean")


def _like_literal(value: str) -> str:
    """Escape LIKE wildcards so an identifier is compared literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass
class Query:
    doi: str | None = None
    isbn: str | None = None
    title: str | None = None
    author: str | None = None
    tags: Sequence[str] = ()
    exact_tags: bool = False
    captured_from: str | None = None
    captured_to: str | None = None
    collection: str | None = None
    text: str | None = None
    fields: dict[str, object] = field(default_factory=dict)
    bbox: dict[str, float] | None = None
    near: tuple[float, float] | None = None
    near_raw: str | None = None
    radius_km: float | None = None
    limit: int = 20
    offset: int = 0
    include_local: bool = False
    include_notes: bool = False
    include_derived: bool = True


@dataclass
class WorkResult:
    work_id: str
    matched_version: str
    versions: list[dict]

    def as_dict(self) -> dict:
        return {
            "work_id": self.work_id,
            "matched_version": self.matched_version,
            "versions": self.versions,
        }


def search(index: Index, query: Query) -> tuple[list[WorkResult], dict]:
    """Run one search and return grouped works plus a query summary."""
    clauses: list[str] = []
    params: list[object] = []

    if query.doi:
        clauses.append("idx.doi_norm = ?")
        params.append(normalize_doi(query.doi))
    if query.isbn:
        clauses.append(_IDENTIFIERS_MATCH)
        params.append(f'%"ISBN":"{_like_literal(normalize_identifier(query.isbn))}"%')
    if query.title:
        terms = [term for term in normalize_text(query.title).split() if term]
        for term in terms:
            clauses.append("idx.title_norm LIKE ?")
            params.append(f"%{term}%")
    if query.author:
        terms = [term for term in normalize_text(query.author).split() if term]
        for term in terms:
            clauses.append("idx.authors_norm LIKE ?")
            params.append(f"%{term}%")
    if query.tags:
        for tag in query.tags:
            normalized = normalize_tag(tag)
            if query.exact_tags:
                clauses.append(
                    "EXISTS (SELECT 1 FROM entry_tags t WHERE t.entry_id = idx.id AND t.tag_norm = ?)"
                )
                params.append(normalized)
            else:
                clauses.append(
                    "EXISTS (SELECT 1 FROM entry_tags t WHERE t.entry_id = idx.id AND "
                    "(t.tag_norm = ? OR (t.tag_norm >= ? AND t.tag_norm < ?)))"
                )
                params.extend([normalized, normalized + "/", normalized + "0"])
    if query.captured_from:
        clauses.append("idx.captured_date IS NOT NULL AND idx.captured_date >= ?")
        params.append(query.captured_from)
    if query.captured_to:
        clauses.append("idx.captured_date IS NOT NULL AND idx.captured_date <= ?")
        params.append(query.captured_to)
    if query.collection:
        collections = [part.strip() for part in query.collection.split(",") if part.strip()]
        clauses.append("idx.collection IN (" + ",".join("?" * len(collections)) + ")")
        params.extend(collections)
    if not query.include_notes:
        clauses.append("(idx.kind IS NULL OR idx.kind NOT IN ('note'))")
    if not query.include_derived:
        clauses.append("idx.record_path IS NOT NULL")
    if query.text:
        terms = [term for term in normalize_text(query.text).split() if term]
        # Identifiers are not tokenised by ``normalize_text``: an ISBN arrives
        # hyphenated or spaced, so the raw query and each of its raw tokens are
        # folded the same way as the JSON blob and compared as whole values.
        # The disjuncts are OR-ed into every term so that extras like "ISBN" do
        # not exclude a valid identifier match; tokens without a digit are
        # skipped because a word like "id" would match every blob carrying an
        # ``id`` key.
        identifiers = sorted(
            {
                _like_literal(normalize_identifier(part))
                for part in (query.text, *query.text.split())
                if any(character.isdigit() for character in part)
            }
        )
        for term in terms:
            disjuncts = (
                "(idx.title_norm LIKE ? OR idx.authors_norm LIKE ? OR idx.tags_norm LIKE ? "
                "OR idx.body_norm LIKE ? OR EXISTS ("
                "SELECT 1 FROM entry_fields f WHERE f.entry_id = idx.id "
                f"AND f.field_key NOT IN ({_TEXT_FIELD_EXCLUDED_SQL}) "
                "AND f.value_norm LIKE ? ESCAPE '\\')"
            )
            params.extend(
                [f"%{term}%", f"%{term}%", f"%{term}%", f"%{term}%",
                 f"%{_like_literal(term)}%"]
            )
            for identifier in identifiers:
                disjuncts += f" OR {_IDENTIFIERS_MATCH}"
                params.append(f'%"{identifier}"%')
            clauses.append(disjuncts + ")")
    for field_key, field_value in query.fields.items():
        conditions, operands = _field_filter_parts(field_value)
        clauses.append(
            "EXISTS (SELECT 1 FROM entry_fields f "
            "WHERE f.entry_id = idx.id AND f.field_key = ? AND "
            + " AND ".join(conditions)
            + ")"
        )
        params.append(normalize_field_key(field_key))
        params.extend(operands)

    gps_clause, gps_params = _gps_filter(query)
    if gps_clause is not None:
        clauses.append(gps_clause)
        params.extend(gps_params)

    where = " AND ".join(clauses) if clauses else "1"
    order_params: list[object] = []
    if query.near is not None:
        lat0, lon0 = query.near
        distance_filter = ""
        if query.bbox is not None:
            distance_filter = (
                " AND g.lat >= ? AND g.lat <= ? AND g.lon >= ? AND g.lon <= ?"
            )
            order_params.extend(
                [
                    query.bbox["lat_min"],
                    query.bbox["lat_max"],
                    query.bbox["lon_min"],
                    query.bbox["lon_max"],
                ]
            )
        order_params.extend([lat0, lon0])
        order_by = (
            "ORDER BY ("
            "SELECT MIN(haversine_km(g.lat, g.lon, ?, ?)) "
            "FROM entry_gps g "
            "WHERE g.entry_id = idx.id"
            + distance_filter
            + ") ASC, (idx.doi != '') DESC, idx.captured_date DESC, "
            "idx.title COLLATE NOCASE, idx.entry_id"
        )
    else:
        order_by = (
            "ORDER BY (idx.doi != '') DESC, idx.captured_date DESC, "
            "idx.title COLLATE NOCASE, idx.entry_id"
        )
    base_sql = f"""
        SELECT * FROM entries idx
        WHERE {where}
        {order_by}
    """
    rows = index.conn.execute(base_sql, [*params, *order_params]).fetchall()

    # A work matches when any of its versions matches; when searching by DOI the
    # other versions of the same work are returned too, and the matched one is
    # identified explicitly.
    grouped: dict[str, list[sqlite3.Row]] = {}
    order: list[str] = []
    matched: dict[str, sqlite3.Row] = {}
    for row in rows:
        key = row["work_id"] or row["entry_id"]
        if key not in grouped:
            order.append(key)
            matched[key] = row
        grouped.setdefault(key, []).append(row)

    # Fill in sibling versions of a matched work (versions that did not match
    # the predicate themselves, e.g. searching the journal DOI).
    work_keys = list(grouped)
    if work_keys:
        placeholders = ",".join("?" * len(work_keys))
        siblings = index.conn.execute(
            f"""
            SELECT * FROM entries
            WHERE COALESCE(NULLIF(work_id, ''), entry_id) IN ({placeholders})
            ORDER BY (doi != '') DESC, captured_date DESC, title COLLATE NOCASE, entry_id
            """,
            work_keys,
        ).fetchall()
        for row in siblings:
            key = row["work_id"] or row["entry_id"]
            if all(existing["entry_id"] != row["entry_id"] for existing in grouped.get(key, [])):
                grouped[key].append(row)

    total = len(grouped)
    page = order[query.offset: query.offset + query.limit]
    results: list[WorkResult] = []
    for key in page:
        versions = [_row_to_dict(index, row, query.include_local) for row in grouped[key]]
        matched_id = matched[key]["entry_id"]
        results.append(
            WorkResult(work_id=key, matched_version=matched_id, versions=versions)
        )
    summary = {
        "total_works": total,
        "returned": len(results),
        "offset": query.offset,
        "limit": query.limit,
        "filters": {
            "doi": query.doi,
            "isbn": query.isbn,
            "title": query.title,
            "author": query.author,
            "tags": list(query.tags),
            "exact_tags": query.exact_tags,
            "captured_from": query.captured_from,
            "captured_to": query.captured_to,
            "collection": query.collection,
            "text": query.text,
            "fields": dict(query.fields),
            "bbox": dict(query.bbox) if query.bbox is not None else None,
            "near": (
                query.near_raw
                if query.near_raw is not None
                else (
                    f"{query.near[0]},{query.near[1]}"
                    if query.near is not None
                    else None
                )
            ),
            "radius_km": query.radius_km,
        },
    }
    return results, summary


def _gps_filter(query: Query) -> tuple[str | None, list[object]]:
    """Build one ``EXISTS`` clause over indexed GPS points for ``bbox`` and/or ``near``.

    Both conditions live in the same subquery so one coordinate pair must
    satisfy them together when both are given, and an entry with several
    matching points is still returned once.
    """
    if query.bbox is None and query.near is None:
        return None, []
    conditions: list[str] = ["g.entry_id = idx.id", "g.lat IS NOT NULL", "g.lon IS NOT NULL"]
    params: list[object] = []
    if query.bbox is not None:
        conditions.append("g.lat >= ? AND g.lat <= ? AND g.lon >= ? AND g.lon <= ?")
        params.extend(
            [
                query.bbox["lat_min"],
                query.bbox["lat_max"],
                query.bbox["lon_min"],
                query.bbox["lon_max"],
            ]
        )
    if query.near is not None:
        lat0, lon0 = query.near
        radius = query.radius_km if query.radius_km is not None else 0.0
        delta_lat = math.degrees(radius / EARTH_RADIUS_KM) + 1e-9
        lat_lo = max(-90.0, lat0 - delta_lat)
        lat_hi = min(90.0, lat0 + delta_lat)
        conditions.append("g.lat >= ? AND g.lat <= ?")
        params.extend([lat_lo, lat_hi])
        if lat_lo > -90.0 and lat_hi < 90.0:
            cos_lat = math.cos(math.radians(max(abs(lat_lo), abs(lat_hi))))
            if cos_lat > 1e-12:
                delta_lon = math.degrees(radius / (EARTH_RADIUS_KM * cos_lat)) + 1e-9
                if delta_lon < 180.0:
                    lon_lo = lon0 - delta_lon
                    lon_hi = lon0 + delta_lon
                    if lon_lo >= -180.0 and lon_hi <= 180.0:
                        conditions.append("g.lon >= ? AND g.lon <= ?")
                        params.extend([lon_lo, lon_hi])
                    elif lon_lo < -180.0:
                        conditions.append("(g.lon >= ? OR g.lon <= ?)")
                        params.extend([lon_lo + 360.0, lon_hi])
                    else:
                        conditions.append("(g.lon >= ? OR g.lon <= ?)")
                        params.extend([lon_lo, lon_hi - 360.0])
        conditions.append("haversine_km(g.lat, g.lon, ?, ?) <= ?")
        params.extend([lat0, lon0, radius])
    clause = (
        "EXISTS (SELECT 1 FROM entry_gps g WHERE "
        + " AND ".join(conditions)
        + ")"
    )
    return clause, params


def list_tags(
    index: Index,
    *,
    prefix: str | None = None,
    collection: str | None = None,
) -> dict:
    """List the hierarchical tag tree with direct and subtree entry counts."""
    collections = (
        [part.strip() for part in collection.split(",") if part.strip()]
        if collection
        else []
    )
    sql = "SELECT id, collection, tags_json FROM entries"
    params: list[object] = []
    if collections:
        sql += " WHERE collection IN (" + ",".join("?" * len(collections)) + ")"
        params.extend(collections)
    sql += " ORDER BY id"
    rows = index.conn.execute(sql, params).fetchall()

    nodes: dict[tuple[str, ...], dict] = {}
    children: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    tagged_entry_ids: set[int] = set()

    for row in rows:
        entry_id = row["id"]
        try:
            raw_tags = json.loads(row["tags_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(raw_tags, list):
            continue
        for raw_tag in raw_tags:
            if not isinstance(raw_tag, str) or validate_tag_syntax(raw_tag) is not None:
                continue
            cleaned = clean_tag(raw_tag)
            display_segments = cleaned.split("/")
            parent_key: tuple[str, ...] = ()
            parent_path = ""
            for display in display_segments:
                key = parent_key + (normalize_tag(display),)
                if key not in nodes:
                    path = f"{parent_path}/{display}" if parent_path else display
                    nodes[key] = {"name": display, "path": path, "direct": set()}
                    children.setdefault(parent_key, []).append(key)
                parent_key = key
                parent_path = nodes[key]["path"]
            nodes[parent_key]["direct"].add(entry_id)
            tagged_entry_ids.add(entry_id)

    totals: dict[tuple[str, ...], set[int]] = {}

    def total_ids(key: tuple[str, ...]) -> set[int]:
        if key in totals:
            return totals[key]
        ids = set(nodes[key]["direct"])
        for child in children.get(key, ()):
            ids |= total_ids(child)
        totals[key] = ids
        return ids

    def sorted_children(key: tuple[str, ...]) -> list[tuple[str, ...]]:
        return sorted(
            children.get(key, ()),
            key=lambda child: (
                nodes[child]["name"].casefold(),
                nodes[child]["name"],
                nodes[child]["path"],
            ),
        )

    def render_node(key: tuple[str, ...]) -> dict:
        node = nodes[key]
        return {
            "name": node["name"],
            "path": node["path"],
            "direct_count": len(node["direct"]),
            "total_count": len(total_ids(key)),
            "children": [render_node(child) for child in sorted_children(key)],
        }

    def flat_entry(key: tuple[str, ...]) -> dict:
        return {
            "tag": nodes[key]["path"],
            "direct_count": len(nodes[key]["direct"]),
            "total_count": len(total_ids(key)),
            "depth": len(key),
        }

    cleaned_prefix: str | None = None
    prefix_key: tuple[str, ...] | None = None
    if prefix:
        normalized_prefix = prefix.strip()
        if normalized_prefix.endswith("/"):
            normalized_prefix = normalized_prefix[:-1]
        normalized_prefix = normalized_prefix.strip()
        candidate = normalized_prefix if normalized_prefix else prefix.strip()
        cleaned_prefix = (
            clean_tag(candidate) if validate_tag_syntax(candidate) is None else candidate.strip()
        )
        prefix_key = tuple(normalize_tag(candidate).split("/"))

    if prefix_key is not None:
        if prefix_key in nodes:
            subtree_keys: list[tuple[str, ...]] = []

            def collect(key: tuple[str, ...]) -> None:
                subtree_keys.append(key)
                for child in children.get(key, ()):
                    collect(child)

            collect(prefix_key)
            tree_nodes = [render_node(prefix_key)]
            flat_keys = subtree_keys
            total_tagged_entries = len(total_ids(prefix_key))
        else:
            tree_nodes = []
            flat_keys = []
            total_tagged_entries = 0
    else:
        tree_nodes = [render_node(key) for key in sorted_children(())]
        flat_keys = list(nodes.keys())
        total_tagged_entries = len(tagged_entry_ids)

    flat_keys.sort(key=lambda key: (nodes[key]["path"].casefold(), nodes[key]["path"]))
    flat_tags = [flat_entry(key) for key in flat_keys]
    return {
        "prefix": cleaned_prefix,
        "collection": collection,
        "total_unique_tags": len(flat_tags),
        "total_tagged_entries": total_tagged_entries,
        "tree": tree_nodes,
        "tags": flat_tags,
    }


def _row_to_dict(index: Index, row: sqlite3.Row, include_local: bool) -> dict:
    from .catalog import Attachment

    attachments = _attachments_for(index, row["id"], include_local)
    data = {
        "entry_id": row["entry_id"],
        "collection": row["collection"],
        "kind": row["kind"],
        "bundle": row["bundle"],
        "record_path": row["record_path"],
        "revision": row["revision"],
        "revision_kind": row["revision_kind"],
        "title": row["title"],
        "doi": row["doi"],
        "work_id": row["work_id"],
        "version_type": row["version_type"],
        "journal": row["journal"],
        "published": row["published"],
        "captured": row["captured"],
        "tags": json.loads(row["tags_json"]),
        "authors": json.loads(row["authors_json"]),
        "identifiers": json.loads(row["identifiers_json"]),
        "extra": json.loads(row["extra_json"]),
        "attachments": attachments,
    }
    warnings = json.loads(row["warnings_json"])
    if warnings:
        data["warnings"] = warnings
    return data


def _attachments_for(index: Index, entry_pk: int, include_local: bool) -> list[dict]:
    rows = index.conn.execute(
        "SELECT path, name, role, annex_tracked, local_present, size FROM attachments "
        "WHERE entry_pk=? ORDER BY path",
        (entry_pk,),
    ).fetchall()
    result = []
    for row in rows:
        item = {
            "path": row["path"],
            "name": row["name"],
            "role": row["role"],
            "annex_tracked": bool(row["annex_tracked"]),
        }
        if row["size"] is not None:
            item["size"] = row["size"]
        if include_local:
            item["local_content"] = "present" if row["local_present"] else "missing"
        result.append(item)
    return result


def lookup_by_path(index: Index, rel_path: str) -> dict | None:
    row = index.conn.execute(
        "SELECT idx.* FROM entries idx WHERE idx.record_path = ? "
        "OR idx.bundle = ? OR idx.entry_id = ? "
        "OR json_extract(idx.extra_json, '$.metadata_path') = ?",
        (rel_path, rel_path, rel_path, rel_path),
    ).fetchone()
    if row is None:
        row = index.conn.execute(
            "SELECT idx.* FROM entries idx WHERE LOWER(idx.entry_id) = LOWER(?)",
            (rel_path,),
        ).fetchone()
    return _row_to_dict(index, row, True) if row else None


def refresh_local_state(index: Index, paths: Sequence[str]) -> int:
    """Update attachment availability for the given paths in one transaction."""
    from .catalog import probe_local_present

    updated = 0
    with index.transaction() as conn:
        for rel_path in paths:
            present = int(probe_local_present(index.library_root / rel_path))
            cursor = conn.execute(
                "UPDATE attachments SET local_present=? WHERE path=?",
                (present, rel_path),
            )
            updated += cursor.rowcount
    return updated
