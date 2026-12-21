"""Refresh the catalog when working files or the Git index change."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .catalog import catalog_scope, catalog_snapshot, head_revision
from .index import Index, IndexStats, snapshot_digest
from .spec import load_spec

if TYPE_CHECKING:
    from .maintenance import MaintenanceManager


@dataclass
class RefreshState:
    generation: int = 0
    built_at: float = 0.0
    checked_at: float = 0.0
    rebuilding: bool = False
    last_error: str | None = None
    build_count: int = 0
    stats: IndexStats | None = None


@dataclass
class IndexManager:
    index: Index
    poll_interval: float = 2.0
    check_interval: float = 0.5
    watch: bool = True
    auto_push: bool = False
    state: RefreshState = field(default_factory=RefreshState)
    _thread: threading.Thread | None = None
    _stop: threading.Event = field(default_factory=threading.Event)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _signatures: dict[str, tuple] = field(default_factory=dict)
    _health: tuple[bool, str | None] = field(default=(False, None), init=False)
    _maintenance: "MaintenanceManager | None" = field(
        default=None, init=False, repr=False
    )

    def start(self) -> None:
        self.refresh_now()
        if self.watch and self._thread is None:
            self._thread = threading.Thread(target=self._watch_loop, name="annex-library-refresh", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self.index.close()

    def attach_maintenance(self, maintenance: "MaintenanceManager") -> None:
        with self._lock:
            self._maintenance = maintenance

    def detach_maintenance(self) -> "MaintenanceManager | None":
        with self._lock:
            previous = self._maintenance
            self._maintenance = None
            return previous

    def notify_write(self) -> None:
        """Ask attached background maintenance to schedule a debounced sync."""
        with self._lock:
            maintenance = self._maintenance
        if maintenance is not None:
            maintenance.notify_write()

    def _watch_loop(self) -> None:
        while not self._stop.wait(self.poll_interval):
            try:
                self.refresh_now()
            except Exception as exc:
                with self._lock:
                    self.state.last_error = f"{type(exc).__name__}: {exc}"
                    self._health = (self.state.stats is not None, self.state.last_error)

    def refresh_now(self, *, force: bool = False) -> bool:
        """Refresh changed bundles, or rebuild the entire index when forced.

        A brand-new manager (every CLI process) has no stats, but its index may
        already be current. The snapshot digest stored in ``meta`` proves that,
        so the process adopts the existing index instead of rebuilding it. The
        freshness check is repeated under the cross-process lock, which also
        stops simultaneous stale rebuilds from racing each other.
        """
        with self._lock:
            try:
                root = self.index.library_root
                spec = load_spec(root)
                revision = head_revision(root)
                files, signatures = catalog_snapshot(root, spec=spec)
                digest = snapshot_digest(signatures, revision)
                changed_paths = [
                    path for path in self._signatures.keys() | signatures.keys()
                    if self._signatures.get(path) != signatures.get(path)
                ]
                config_changed = "config.json" in changed_paths
                scopes = {
                    scope for path in changed_paths
                    if (scope := catalog_scope(path, spec=spec)) is not None
                }
                existing = self.state.stats
                self.state.checked_at = time.monotonic()
                if not force and existing and not config_changed and not scopes and revision == existing.revision and self.index.exists():
                    return False
                self.state.rebuilding = True
                with self.index.write_lock():
                    if not force:
                        adopted = self.index.fresh_stats(digest, revision)
                        if adopted is not None:
                            self._signatures = signatures
                            self.state.built_at = self.index.path.stat().st_mtime
                            self.state.generation += 1
                            self.state.stats = adopted
                            self.state.last_error = None
                            self._health = (True, None)
                            return False
                    if force or config_changed or not existing or not self.index.exists():
                        stats = self.index._build(
                            files=files, signatures=signatures, revision=revision, digest=digest
                        )
                    else:
                        stats = self.index._refresh(
                            files, scopes, revision, digest=digest
                        )
                self._signatures = signatures
                self.state.built_at = time.time()
                self.state.generation += 1
                self.state.build_count += 1
                self.state.stats = stats
                self.state.last_error = None
                self._health = (True, None)
                return True
            except Exception as exc:
                self.state.last_error = f"{type(exc).__name__}: {exc}"
                self._health = (self.state.stats is not None, self.state.last_error)
                raise
            finally:
                self.state.rebuilding = False

    def ensure_fresh(self) -> bool:
        with self._lock:
            stats = self.state.stats
            watch = self.watch
            thread = self._thread
            checked_at = self.state.checked_at
        if stats is None or not self.index.exists():
            return self.refresh_now()
        # Serve the published snapshot while the watchdog scans for changes.
        if watch and thread is not None:
            return False
        if time.monotonic() - checked_at >= self.check_interval:
            return self.refresh_now()
        return False

    def health_snapshot(self) -> tuple[bool, str | None]:
        """Return a lock-free readiness snapshot without touching the catalog."""
        return self._health

    def is_stale(self) -> bool:
        try:
            _, signatures = catalog_snapshot(self.index.library_root)
            revision = head_revision(self.index.library_root)
            with self._lock:
                stats = self.state.stats
                current_signatures = self._signatures
            return (
                stats is None
                or signatures != current_signatures
                or stats.revision != revision
            )
        except Exception:
            return True

    def describe(self) -> dict:
        with self._lock:
            generation = self.state.generation
            built_at = self.state.built_at
            stats = self.state.stats
            build_count = self.state.build_count
            last_error = self.state.last_error
            maintenance = self._maintenance
        stale = self.is_stale()
        payload: dict[str, Any] = {
            "generation": generation,
            "index_path": str(self.index.path),
            "library_root": str(self.index.library_root),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(built_at))
            if built_at else None,
            "entries": stats.entries if stats else None,
            "attachments": stats.attachments if stats else None,
            "diagnostics": stats.diagnostics if stats else None,
            "build_ms": round(stats.duration_ms, 1) if stats else None,
            "rebuilds": build_count,
            "stale": stale,
            "last_error": last_error,
        }
        if maintenance is not None:
            payload["maintenance"] = maintenance.describe()
        return payload
