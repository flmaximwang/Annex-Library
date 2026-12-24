"""The public tools of the Annex Library service."""

from __future__ import annotations

import math
import subprocess
import time
from pathlib import Path, PurePosixPath

from .catalog import annex_present_paths, probe_local_present
from .index import (
    FieldFilterError,
    Index,
    Query,
    list_tags,
    lookup_by_path,
    refresh_local_state,
    search,
    validate_field_filter,
)
from .metadata_extract import extract_metadata
from .normalize import clean_tag, parse_iso_date, validate_tag_syntax
from .refresh import IndexManager
from .spec import SpecError, load_spec
from .validation import check_catalog, parse_strict_iso_date
from .writes import WriteError, delete_records, edit_record, save_record, sync_archive, tag_records

TOOL_SEARCH = "annex-lib-search"
TOOL_TAGS = "annex-lib-tags"
TOOL_TAG = "annex-lib-tag"
TOOL_SAVE = "annex-lib-save"
TOOL_EDIT = "annex-lib-edit"
TOOL_DELETE = "annex-lib-delete"
TOOL_CHECK = "annex-lib-check"
TOOL_EXTRACT_METADATA = "annex-lib-extract-metadata"
TOOL_SYNC = "annex-lib-sync"


class ToolError(Exception):
    """Error that is safe to show to an MCP caller."""

    def __init__(self, message: str, *, code: str = "error", detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def _iso_date(value: str | None, field: str) -> str | None:
    if not value:
        return None
    parsed = parse_iso_date(value)
    if parsed is None:
        raise ToolError(f"{field} is not an ISO date: {value!r}", code="invalid_argument")
    return parsed.isoformat()


# --------------------------------------------------------------------------- #
# annex-lib-search
# --------------------------------------------------------------------------- #


def _validate_search_fields(fields: object) -> dict[str, object]:
    """Validate ``fields`` and convert scalar values to query strings."""
    if not isinstance(fields, dict):
        raise ToolError(
            "fields must be an object mapping keys to scalar values or operator objects",
            code="invalid_argument",
        )
    converted: dict[str, object] = {}
    for key, value in fields.items():
        if not isinstance(key, str) or not key.strip():
            raise ToolError(
                f"invalid fields key {key!r}: keys must be nonempty strings",
                code="invalid_argument",
            )
        try:
            validate_field_filter(value)
        except FieldFilterError as exc:
            raise ToolError(
                f"invalid value for fields[{key!r}]: {exc}",
                code="invalid_argument",
            ) from exc
        if isinstance(value, bool):
            converted[key] = "true" if value else "false"
        elif isinstance(value, (int, float)):
            converted[key] = str(value)
        elif isinstance(value, str):
            converted[key] = value
        elif isinstance(value, dict):
            converted[key] = value
        else:
            raise ToolError(
                f"invalid value for fields[{key!r}]: must be a scalar or operator object",
                code="invalid_argument",
            )
    return converted


def _finite_number(value: object, label: str) -> float:
    """Return a finite float for a non-bool numeric value or raise ToolError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError(f"{label} must be a finite number", code="invalid_argument")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ToolError(f"{label} must be a finite number", code="invalid_argument") from exc
    if not math.isfinite(number):
        raise ToolError(f"{label} must be a finite number", code="invalid_argument")
    return number


_BBOX_KEYS = ("lat_min", "lat_max", "lon_min", "lon_max")


def _parse_bbox(bbox: object) -> dict[str, float]:
    """Validate a GPS bounding box object and return floats for its four keys."""
    if not isinstance(bbox, dict):
        raise ToolError(
            "bbox must be an object with lat_min, lat_max, lon_min and lon_max",
            code="invalid_argument",
        )
    keys = set(bbox)
    expected = set(_BBOX_KEYS)
    if keys != expected:
        missing = sorted(expected - keys)
        extra = sorted(keys - expected)
        detail = []
        if missing:
            detail.append(f"missing {', '.join(missing)}")
        if extra:
            detail.append(f"unexpected {', '.join(str(key) for key in extra)}")
        raise ToolError(
            "bbox must have exactly lat_min, lat_max, lon_min and lon_max ("
            + "; ".join(detail)
            + ")",
            code="invalid_argument",
        )
    parsed = {
        key: _finite_number(bbox[key], f"bbox[{key!r}]") for key in _BBOX_KEYS
    }
    if not (-90.0 <= parsed["lat_min"] <= parsed["lat_max"] <= 90.0):
        raise ToolError(
            "bbox latitude bounds must satisfy -90 <= lat_min <= lat_max <= 90",
            code="invalid_argument",
        )
    if not (-180.0 <= parsed["lon_min"] <= parsed["lon_max"] <= 180.0):
        raise ToolError(
            "bbox longitude bounds must satisfy -180 <= lon_min <= lon_max <= 180",
            code="invalid_argument",
        )
    return parsed


def _parse_near(
    near: object, radius_km: object
) -> tuple[tuple[float, float] | None, str | None, float | None]:
    """Validate ``near`` + ``radius_km`` and return (point, raw text, radius)."""
    if near is None and radius_km is None:
        return None, None, None
    if near is None:
        raise ToolError(
            "near is required when radius_km is provided", code="invalid_argument"
        )
    if radius_km is None:
        raise ToolError(
            "radius_km is required when near is provided", code="invalid_argument"
        )
    if not isinstance(near, str):
        raise ToolError(
            'near must be a "lat,lon" string', code="invalid_argument"
        )
    raw = near.strip()
    parts = raw.split(",")
    if len(parts) != 2:
        raise ToolError(
            f'near must be "lat,lon" in decimal degrees: {near!r}',
            code="invalid_argument",
        )
    try:
        lat = float(parts[0].strip())
        lon = float(parts[1].strip())
    except ValueError as exc:
        raise ToolError(
            f'near must be "lat,lon" in decimal degrees: {near!r}',
            code="invalid_argument",
        ) from exc
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ToolError("near coordinates must be finite numbers", code="invalid_argument")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ToolError(
            "near must satisfy -90 <= lat <= 90 and -180 <= lon <= 180",
            code="invalid_argument",
        )
    radius = _finite_number(radius_km, "radius_km")
    if radius < 0:
        raise ToolError("radius_km must be >= 0", code="invalid_argument")
    return (lat, lon), raw, radius


def annex_lib_search(
    manager: IndexManager,
    *,
    doi: str | None = None,
    isbn: str | None = None,
    title: str | None = None,
    author: str | None = None,
    tags: list[str] | None = None,
    exact_tags: bool = False,
    captured_from: str | None = None,
    captured_to: str | None = None,
    collection: str | None = None,
    text: str | None = None,
    fields: dict[str, object] | None = None,
    bbox: dict[str, object] | None = None,
    near: str | None = None,
    radius_km: float | None = None,
    limit: int = 20,
    offset: int = 0,
    include_local_status: bool = False,
    include_attachments: bool = True,
) -> dict:
    """Search the catalog and return works with their versions and attachments."""
    if isbn is not None:
        isbn = isbn.strip() or None
    converted_fields = _validate_search_fields(fields) if fields is not None else {}
    parsed_bbox = _parse_bbox(bbox) if bbox is not None else None
    parsed_near, near_raw, parsed_radius = _parse_near(near, radius_km)
    if not any(
        [
            doi,
            isbn,
            title,
            author,
            tags,
            captured_from,
            captured_to,
            collection,
            text,
            converted_fields,
            parsed_bbox,
            parsed_near,
        ]
    ):
        raise ToolError(
            "at least one search criterion is required "
            "(doi, isbn, title, author, tags, captured_from/captured_to, collection, "
            "fields, text, bbox or near/radius_km)",
            code="invalid_argument",
        )
    if tags is not None:
        for tag in tags:
            reason = validate_tag_syntax(tag)
            if reason is not None:
                raise ToolError(f"invalid tag {tag!r}: {reason}", code="invalid_argument")
    if isbn is not None:
        digits = isbn.replace("-", "").replace(" ", "").upper()
        if len(digits) == 10:
            valid = digits[:9].isdigit() and (digits[9].isdigit() or digits[9] == "X")
        else:
            valid = len(digits) == 13 and digits.isdigit()
        if not valid:
            raise ToolError(
                f"isbn is not a 10- or 13-digit ISBN: {isbn!r}", code="invalid_argument"
            )
    if limit < 1 or limit > 100:
        raise ToolError("limit must be between 1 and 100", code="invalid_argument")
    if offset < 0:
        raise ToolError("offset must be >= 0", code="invalid_argument")

    date_from = _iso_date(captured_from, "captured_from")
    date_to = _iso_date(captured_to, "captured_to")
    if date_from and date_to and date_from > date_to:
        raise ToolError("captured_from is after captured_to", code="invalid_argument")

    index = manager.index
    try:
        manager.ensure_fresh()
    except SpecError as exc:
        raise ToolError(str(exc), code="invalid_config") from exc

    query = Query(
        doi=doi,
        isbn=isbn,
        title=title,
        author=author,
        tags=list(tags or []),
        exact_tags=exact_tags,
        captured_from=date_from,
        captured_to=date_to,
        collection=collection,
        text=text,
        fields=converted_fields,
        bbox=parsed_bbox,
        near=parsed_near,
        near_raw=near_raw,
        radius_km=parsed_radius,
        limit=limit,
        offset=offset,
        include_local=include_local_status,
    )
    started = time.perf_counter()
    with index.reading():
        works, summary = search(index, query)
        revision = index.meta("library_revision")
        built_at = index.meta("built_at")
    with manager._lock:
        generation = manager.state.generation
    elapsed_ms = (time.perf_counter() - started) * 1000

    if include_local_status and include_attachments:
        attachments = [
            attachment
            for work in works
            for version in work.versions
            for attachment in version.get("attachments", [])
        ]
        root = index.library_root
        try:
            present = annex_present_paths(
                root, sorted({a["path"] for a in attachments if a["annex_tracked"]})
            )
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            raise ToolError("Unable to query git-annex availability", code="annex_status_failed") from exc
        for attachment in attachments:
            path = attachment["path"]
            available = (
                path in present
                if attachment["annex_tracked"]
                else probe_local_present(root / path)
            )
            attachment["local_content"] = "present" if available else "missing"
    if not include_attachments:
        for work in works:
            for version in work.versions:
                version.pop("attachments", None)

    payload = {
        "query": summary["filters"],
        "total_works": summary["total_works"],
        "returned": summary["returned"],
        "offset": summary["offset"],
        "limit": summary["limit"],
        "works": [work.as_dict() for work in works],
        "index": {
            "generation": generation,
            "library_revision": revision,
            "built_at": built_at,
            "local_status": "requested" if include_local_status else "not requested",
        },
        "took_ms": round(elapsed_ms, 2),
    }
    if include_local_status and include_attachments:
        payload["index"]["local_status_method"] = "git-annex batch for the returned page"
    return payload


def annex_lib_tags(
    manager: IndexManager,
    *,
    prefix: str | None = None,
    collection: str | None = None,
) -> dict:
    """List hierarchical tags and their direct/subtree entry counts."""
    cleaned_prefix: str | None = None
    if prefix is not None:
        if not isinstance(prefix, str):
            raise ToolError(f"invalid tag {prefix!r}: tag must be a string", code="invalid_argument")
        stripped = prefix.strip()
        if stripped.endswith("/"):
            stripped = stripped[:-1]
        stripped = stripped.strip()
        reason = validate_tag_syntax(stripped)
        if reason is not None:
            raise ToolError(f"invalid tag {stripped!r}: {reason}", code="invalid_argument")
        cleaned_prefix = clean_tag(stripped)

    index = manager.index
    try:
        manager.ensure_fresh()
    except SpecError as exc:
        raise ToolError(str(exc), code="invalid_config") from exc
    started = time.perf_counter()
    with index.reading():
        result = list_tags(index, prefix=cleaned_prefix, collection=collection)
        revision = index.meta("library_revision")
        built_at = index.meta("built_at")
    with manager._lock:
        generation = manager.state.generation
    elapsed_ms = (time.perf_counter() - started) * 1000
    return {
        **result,
        "index": {
            "generation": generation,
            "library_revision": revision,
            "built_at": built_at,
        },
        "took_ms": round(elapsed_ms, 2),
    }


def annex_lib_tag(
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
    """Add, remove, replace, clear, or globally rename hierarchical tags."""
    try:
        return tag_records(
            manager,
            paths=paths,
            add=add,
            remove=remove,
            set_tags=set_tags,
            clear=clear,
            revision=revision,
            rename_from=rename_from,
            rename_to=rename_to,
            request_id=request_id,
        )
    except WriteError as exc:
        raise ToolError(str(exc), code=exc.code, detail=exc.detail) from exc


def annex_lib_locate_attachments(
    manager: IndexManager,
    *,
    path: str | None = None,
    entry_id: str | None = None,
    refresh_local: bool = False,
) -> dict:
    """Return tracked attachments for one bundle and their local availability."""
    if not path and not entry_id:
        raise ToolError("path or entry_id is required", code="invalid_argument")
    key = (path or entry_id or "").rstrip("/")
    try:
        manager.ensure_fresh()
    except SpecError as exc:
        raise ToolError(str(exc), code="invalid_config") from exc
    with manager.index.reading():
        record = lookup_by_path(manager.index, key)
        if record is None:
            raise ToolError(f"no catalog record for {path or entry_id!r}", code="not_found")
        if refresh_local:
            refresh_local_state(manager.index, [a["path"] for a in record.get("attachments", [])])
            record = lookup_by_path(manager.index, key) or record
    attachments = record.get("attachments", [])
    present = sum(1 for a in attachments if a.get("local_content") == "present")
    missing = [
        a
        for a in attachments
        if a.get("local_content") == "missing"
        or (a.get("annex_tracked") and not a.get("local_content"))
    ]
    return {
        "entry_id": record["entry_id"],
        "record_path": record["record_path"],
        "metadata_path": record["extra"].get("metadata_path") or f"{record['bundle']}/metadata.json",
        "bundle": record["bundle"],
        "revision": record["revision"],
        "attachments": attachments,
        "summary": {
            "tracked": len(attachments),
            "local_present": present,
            "local_missing": len(attachments) - present,
        },
        "missing": missing,
    }


def annex_lib_check(
    manager: IndexManager,
    *,
    path: str | None = None,
    as_of: str | None = None,
) -> dict:
    selected = PurePosixPath(path or ".")
    if selected.is_absolute() or ".." in selected.parts or "\x00" in str(selected):
        raise ToolError("path must be relative to the Library checkout", code="invalid_argument")
    parsed_as_of = None
    if as_of is not None:
        parsed_as_of = parse_strict_iso_date(as_of)
        if parsed_as_of is None:
            raise ToolError(
                f"as_of must be a valid YYYY-MM-DD ISO date, got {as_of!r}",
                code="invalid_argument",
            )
    root = manager.index.library_root
    try:
        spec = load_spec(root)
    except SpecError as exc:
        raise ToolError(str(exc), code="invalid_config") from exc
    files, diagnostics = check_catalog(root, spec=spec, as_of=parsed_as_of)
    prefix = selected.as_posix()
    if prefix != ".":
        if not (root / selected).exists() and not any(
            p == prefix or p.startswith(prefix + "/") for p in files
        ):
            raise ToolError(f"No such archive path: {prefix}", code="not_found")
        diagnostics = [
            d for d in diagnostics if d["path"] == prefix or d["path"].startswith(prefix + "/")
        ]
    return {
        "path": prefix,
        "ok": not any(d["severity"] == "error" for d in diagnostics),
        "diagnostics": diagnostics,
        "config": spec.describe(),
    }


def annex_lib_save(
    manager: IndexManager,
    *,
    metadata: dict,
    staged_files: list[str] | None = None,
    request_id: str | None = None,
    local: bool = False,
) -> dict:
    try:
        return save_record(manager, metadata, staged_files, request_id, local=local)
    except WriteError as exc:
        raise ToolError(str(exc), code=exc.code, detail=exc.detail) from exc


def annex_lib_edit(
    manager: IndexManager,
    *,
    path: str,
    revision: str,
    field_updates: dict,
    staged_files: list[str] | None = None,
    request_id: str | None = None,
) -> dict:
    try:
        return edit_record(
            manager,
            path,
            revision,
            field_updates,
            request_id,
            staged_files=staged_files,
        )
    except WriteError as exc:
        raise ToolError(str(exc), code=exc.code, detail=exc.detail) from exc


def annex_lib_delete(
    manager: IndexManager,
    *,
    paths: list[str],
    revisions: list[str],
    request_id: str | None = None,
) -> dict:
    """Delete one or more catalog bundles in one atomic Git commit."""
    try:
        return delete_records(
            manager,
            paths=paths,
            revisions=revisions,
            request_id=request_id,
        )
    except WriteError as exc:
        raise ToolError(str(exc), code=exc.code, detail=exc.detail) from exc


def annex_lib_extract_metadata(
    manager: IndexManager,
    *,
    path: str,
    collection: str | None = None,
    doi: str | None = None,
    isbn: str | None = None,
    local: bool = False,
) -> dict:
    """Extract metadata from a local PDF (or Library bundle) with optional online enrichment."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise ToolError("path must be a readable PDF or bundle path", code="invalid_argument")

    root = manager.index.library_root
    try:
        spec = load_spec(root)
    except SpecError as exc:
        raise ToolError(str(exc), code="invalid_config") from exc

    if collection is not None:
        if not isinstance(collection, str) or not collection.strip():
            raise ToolError("collection must be a nonempty string", code="invalid_argument")
        if not spec.enabled(collection):
            raise ToolError(
                f"Collection {collection} is not enabled by config.json",
                code="collection_disabled",
                detail={"collection": collection},
            )

    raw = Path(path)
    bundle_name: str | None = None
    pdf_path: Path | None = None

    if raw.is_absolute():
        if raw.is_dir():
            bundle_name = raw.name
            pdfs = sorted(p for p in raw.iterdir() if p.suffix.casefold() == ".pdf")
            pdf_path = pdfs[0] if pdfs else None
        elif raw.exists() or raw.is_symlink():
            pdf_path = raw
            bundle_name = raw.parent.name
        else:
            raise ToolError(f"Path does not exist: {path}", code="not_found")
    else:
        rel = PurePosixPath(path)
        if ".." in rel.parts:
            raise ToolError("path must stay inside the Library checkout", code="invalid_argument")
        target = root / rel
        if not (target.exists() or target.is_symlink()):
            raise ToolError(f"No such archive path: {path}", code="not_found")
        if target.is_dir():
            bundle_name = target.name
            if collection is None and rel.parts and spec.enabled(rel.parts[0]):
                collection = rel.parts[0]
            pdfs = sorted(p for p in target.iterdir() if p.suffix.casefold() == ".pdf")
            pdf_path = pdfs[0] if pdfs else None
        else:
            pdf_path = target
            bundle_name = target.parent.name
            if collection is None and rel.parts and spec.enabled(rel.parts[0]):
                collection = rel.parts[0]

    seed: dict[str, object] = {}
    if doi:
        seed["doi"] = doi
    if isbn:
        seed["isbn"] = isbn

    result = extract_metadata(
        collection=collection,
        pdf_path=pdf_path,
        metadata=seed or None,
        bundle_name=bundle_name,
        local_only=local,
        spec=spec,
    )
    payload_meta = dict(result["fields"])
    if result["sources"]:
        payload_meta["sources"] = result["sources"]
    return {
        "collection": result["collection"],
        "ok": result["ok"],
        "metadata": payload_meta,
        "missing": result["missing"],
        "local_only": result["local_only"],
        "warnings": result["warnings"],
    }


def annex_lib_sync(
    manager: IndexManager,
    *,
    remote: str | None = None,
    direction: str = "both",
    content: bool = True,
) -> dict:
    """Synchronize commits and optional git-annex content with configured remotes."""
    try:
        return sync_archive(
            manager,
            remote=remote,
            direction=direction,
            content=content,
        )
    except WriteError as exc:
        raise ToolError(str(exc), code=exc.code, detail=exc.detail) from exc
