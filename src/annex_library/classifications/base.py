"""Shared interface for pluggable catalog classification handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..spec import CollectionSpec

_NON_BIBLIOGRAPHY = frozenset({"stage", "captured", "tags"})


def _issue(path: str, rule: str, message: str, repair: str, *, severity: str = "error") -> dict:
    return {"path": path, "rule": rule, "severity": severity, "message": message, "repair": repair}


def _absent(fields: Mapping[str, object], name: str) -> bool:
    """Return whether a metadata field is missing or empty."""
    if name not in fields:
        return True
    value = fields[name]
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if name == "authors":
        return not isinstance(value, (list, tuple)) or not value
    return False


def _fill_absent(fields: dict[str, Any], candidate: Mapping[str, object]) -> None:
    """Fill empty metadata fields from a lookup result without overwriting values."""
    for key, value in candidate.items():
        if key == "raw" or value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, (list, tuple)) and key == "authors" and not value:
            continue
        if _absent(fields, key):
            fields[key] = value


class ClassificationHandler:
    """Default handler for collections without a specialized classifier."""

    name: str = "base"

    def skip_path(self, rel_path: str, col_spec: CollectionSpec) -> bool:
        return False

    def extract_bundle_hints(self, bundle_name: str, fields: dict[str, Any]) -> None:
        return None

    def normalize_save_fields(self, fields: dict[str, Any], col_spec: CollectionSpec) -> None:
        return None

    def enrich_metadata(
        self,
        fields: dict[str, Any],
        sources: dict[str, Any],
        warnings: list[str],
        *,
        required: tuple[str, ...],
        local_only: bool,
    ) -> None:
        return None

    def resolve_bundle(
        self,
        root: Path,
        col_spec: CollectionSpec,
        fields: dict[str, Any],
        *,
        title_slug: str,
        ensure_safe: Callable[[Path, str], Path],
        conflict_error: Callable[..., Exception],
    ) -> str:
        rel_bundle = col_spec.render_bundle(fields, wildcard=title_slug)
        if col_spec.bundle_depth == 1 and col_spec.case_insensitive:
            ensure_safe(root, f"{col_spec.name}/placeholder")
            collection_root = root / col_spec.name
            matches = (
                sorted(
                    entry.name
                    for entry in collection_root.iterdir()
                    if entry.is_dir() and entry.name.casefold() == rel_bundle.casefold()
                )
                if collection_root.is_dir()
                else []
            )
            if len(matches) > 1:
                raise conflict_error(f"Multiple archive directories match {rel_bundle}")
            if matches:
                return f"{col_spec.name}/{matches[0]}"
        if col_spec.bundle_depth >= 2 and col_spec.bundle.has_wildcard:
            parent_rel, folder = rel_bundle.rsplit("/", 1)
            ensure_safe(root, f"{col_spec.name}/{parent_rel}/placeholder")
            parent = root / col_spec.name / parent_rel
            if parent.is_dir():
                existing = sorted(entry.name for entry in parent.iterdir() if entry.is_dir())
                if existing and existing != [folder]:
                    raise conflict_error(
                        f"Entry {parent_rel} is already archived as {existing[0]}",
                        bundle=f"{col_spec.name}/{parent_rel}/{existing[0]}",
                    )
        ensure_safe(root, f"{col_spec.name}/{rel_bundle}")
        return f"{col_spec.name}/{rel_bundle}"

    def validate_entry(
        self,
        bundle_rel: str,
        fields: dict[str, Any],
        col_spec: CollectionSpec,
        *,
        metadata_path: str,
    ) -> list[dict]:
        return []

    def check_collection(
        self,
        root: Path,
        files: Mapping[str, str],
        col_spec: CollectionSpec,
    ) -> list[dict]:
        return []
