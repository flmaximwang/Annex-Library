"""Export search results from the Annex Library into a link directory.

The exporter mirrors the current page of a search result (only each work's
``matched_version``) as directory symlinks or Windows ``.lnk`` shortcuts.  It
never copies attachment content: the export directory is a thin, manifest-backed
view of the Library bundles, and missing git-annex content is reported honestly
instead of being hidden.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PosixPath, PureWindowsPath, WindowsPath

from .catalog import annex_present_paths, probe_local_present

EXPORT_SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"

# A WindowsPath/PosixPath chosen by the real platform rather than by ``os.name``
# so tests that monkeypatch ``os.name`` to exercise the Windows shortcut path
# still operate on paths from the host platform.
_NATIVE_PATH = WindowsPath if sys.platform == "win32" else PosixPath

_LINK_CLSID = bytes.fromhex("0114020000000000C000000000000046")
_LINK_HEADER_SIZE = 0x4C
_LINK_FLAG_HAS_LINK_TARGET_ID_LIST = 0x01
_LINK_FLAG_HAS_LINK_INFO = 0x02
_LINK_FLAG_HAS_WORKING_DIR = 0x10
_LINK_FLAG_IS_UNICODE = 0x80
_LINK_INFO_HEADER_SIZE_EXTENDED = 0x24
_LINK_INFO_HEADER_SIZE_STANDARD = 0x1C
_LINK_INFO_FLAG_VOLUME_ID_AND_LOCAL_BASE_PATH = 0x01
_DRIVE_FIXED = 3
_TERMINAL_BLOCK = b"\x00\x00\x00\x00"
_ROOT_ITEM_MY_COMPUTER = bytes.fromhex(
    "14001f50e04fd020ea3a6910a2d808002b30309d"
)
_DRIVE_ITEM_SIZE = 25
_DRIVE_ITEM_CLASS = 0x2F
_FILE_ENTRY_CLASS_DIRECTORY = 0x31
_FILE_ENTRY_CLASS_FILE = 0x32
_FILE_ENTRY_CLASS_UNICODE_NAME = 0x04
_FILE_ENTRY_EXTENSION_VERSION = 9
_FILE_ENTRY_EXTENSION_SIGNATURE = 0xBEEF0004

_PS_PAYLOAD_ENV = "ANNEX_LIBRARY_EXPORT_LNK_PAYLOAD"
_PS_SCRIPT = """
$ErrorActionPreference = 'Stop'
try {
  $items = @([System.IO.File]::ReadAllText($env:ANNEX_LIBRARY_EXPORT_LNK_PAYLOAD, [System.Text.Encoding]::UTF8) | ConvertFrom-Json)
  $shell = New-Object -ComObject WScript.Shell
  foreach ($item in $items) {
    $shortcut = $shell.CreateShortcut([string]$item.link)
    $shortcut.TargetPath = [string]$item.target
    $shortcut.WorkingDirectory = [string]$item.target
    $shortcut.Save()
  }
} catch {
  Write-Error $_
  exit 1
}
"""


class ExportError(Exception):
    """A failure that is safe to report to a CLI or MCP caller."""

    def __init__(self, code: str, message: str, *, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


# --------------------------------------------------------------------------- #
# Link modes and Windows shortcuts
# --------------------------------------------------------------------------- #


def resolve_link_mode(link_mode: str = "auto") -> str:
    """Resolve ``auto`` to the host's preferred link representation."""
    if link_mode == "auto":
        return "shortcut" if os.name == "nt" else "symlink"
    if link_mode in ("symlink", "shortcut"):
        return link_mode
    raise ExportError(
        "invalid_argument",
        f"link_mode must be 'auto', 'symlink' or 'shortcut': {link_mode!r}",
    )


def _parent_directory(path: str) -> str:
    index = max(path.rfind("/"), path.rfind("\\"))
    if index < 0:
        return ""
    if index == 0:
        return path[0]
    prefix = path[:index]
    if len(prefix) == 2 and prefix[1] == ":":
        return prefix + path[index]
    return prefix


def _ansi_encode(text: str) -> bytes:
    encoding = "mbcs" if sys.platform == "win32" else "cp1252"
    try:
        return text.encode(encoding, errors="replace")
    except LookupError:
        return text.encode("cp1252", errors="replace")


def _drive_shell_item(drive_letter: str) -> bytes:
    """Build a 0x2F volume ITEMID for ``<drive>:\\``."""
    name = (drive_letter + ":\\").encode("ascii") + b"\x00"
    body = bytes([_DRIVE_ITEM_CLASS]) + name
    return (
        struct.pack("<H", _DRIVE_ITEM_SIZE)
        + body
        + b"\x00" * (_DRIVE_ITEM_SIZE - 2 - len(body))
    )


def _file_entry_shell_item(component: str, *, is_directory: bool) -> bytes:
    """Build one 0x31/0x32 (or 0x35/0x36 UTF-16) file-entry ITEMID."""
    class_type = (
        _FILE_ENTRY_CLASS_DIRECTORY if is_directory else _FILE_ENTRY_CLASS_FILE
    )
    if component.isascii():
        primary = component.encode("ascii") + b"\x00"
    else:
        class_type |= _FILE_ENTRY_CLASS_UNICODE_NAME
        primary = component.encode("utf-16-le") + b"\x00\x00"

    body = bytearray()
    body.extend((class_type, 0x00))
    body += struct.pack("<I", 0)  # file size
    body += struct.pack("<I", 0)  # FAT modification date/time
    body += struct.pack("<H", 0x10 if is_directory else 0x20)
    body += primary
    if len(body) % 2:
        body += b"\x00"

    first_extension_offset = 2 + len(body)
    long_name = component.encode("utf-16-le") + b"\x00\x00"
    extension_length = 36 + len(long_name) + 2
    if (
        first_extension_offset > 0xFFFF
        or extension_length > 0xFFFF
        or 2 + len(body) + extension_length > 0xFFFF
    ):
        return b""
    extension = bytearray()
    extension += struct.pack("<H", 0)  # extension size placeholder
    extension += struct.pack("<H", _FILE_ENTRY_EXTENSION_VERSION)
    extension += struct.pack("<I", _FILE_ENTRY_EXTENSION_SIGNATURE)
    extension += struct.pack("<I", 0)  # creation FAT date/time
    extension += struct.pack("<I", 0)  # last access FAT date/time
    long_name_offset_pos = len(extension)
    extension += struct.pack("<H", 0)
    extension += b"\x00\x00"  # version >= 7 unknown
    extension += b"\x00" * 8  # NTFS file reference
    extension += b"\x00" * 8  # unknown
    long_name_offset = len(extension)
    extension[long_name_offset_pos : long_name_offset_pos + 2] = struct.pack(
        "<H", long_name_offset
    )
    extension += long_name
    extension += struct.pack("<H", first_extension_offset)
    extension[0:2] = struct.pack("<H", len(extension))
    body += extension

    total = 2 + len(body)
    if total > 0xFFFF:
        return b""
    return struct.pack("<H", total) + bytes(body)


def _target_id_list(target_path: str, *, is_directory: bool) -> bytes:
    """Build a LinkTargetIDList for local drive paths, or ``b""``."""
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", target_path, re.DOTALL)
    if not match:
        return b""
    drive_letter = match.group(1).upper()
    components = [part for part in re.split(r"[\\/]+", match.group(2)) if part]
    items = [_ROOT_ITEM_MY_COMPUTER, _drive_shell_item(drive_letter)]
    for index, component in enumerate(components):
        component_is_directory = index < len(components) - 1 or is_directory
        item = _file_entry_shell_item(component, is_directory=component_is_directory)
        if not item:
            return b""
        items.append(item)
    id_list = b"".join(items) + b"\x00\x00"
    if len(id_list) > 0xFFFF:
        return b""
    return id_list


def build_lnk_bytes(target_path: str, *, is_directory: bool = True) -> bytes:
    """Build a minimal ``[MS-SHLLINK]`` ``.lnk`` file pointing at *target_path*."""
    if not target_path or "\x00" in target_path:
        raise ValueError("target_path must be a non-empty string without NUL bytes")

    working_dir = target_path if is_directory else _parent_directory(target_path)
    working_bytes = working_dir.encode("utf-16-le")
    working_units = len(working_bytes) // 2

    flags = _LINK_FLAG_HAS_LINK_INFO | _LINK_FLAG_IS_UNICODE
    if working_units <= 0xFFFF:
        flags |= _LINK_FLAG_HAS_WORKING_DIR
        string_data = struct.pack("<H", working_units) + working_bytes
    else:
        string_data = b""
    id_list = _target_id_list(target_path, is_directory=is_directory)
    if id_list:
        flags |= _LINK_FLAG_HAS_LINK_TARGET_ID_LIST

    file_attributes = 0x10 if is_directory else 0x20
    header = struct.pack(
        "<I16sIIQQQIIIHHII",
        _LINK_HEADER_SIZE,
        _LINK_CLSID,
        flags,
        file_attributes,
        0,  # CreationTime
        0,  # AccessTime
        0,  # WriteTime
        0,  # FileSize
        0,  # IconIndex
        1,  # ShowCommand = SW_SHOWNORMAL
        0,  # HotKey
        0,  # Reserved1
        0,  # Reserved2
        0,  # Reserved3
    )

    volume_id = struct.pack("<IIII", 0x11, _DRIVE_FIXED, 0, 0x10) + b"\x00"
    ansi_path = _ansi_encode(target_path) + b"\x00"
    ansi_suffix = b"\x00"
    unicode_path = target_path.encode("utf-16-le") + b"\x00\x00"
    unicode_suffix = b"\x00\x00"

    volume_id_offset = _LINK_INFO_HEADER_SIZE_EXTENDED
    local_base_path_offset = volume_id_offset + len(volume_id)
    common_path_suffix_offset = local_base_path_offset + len(ansi_path)
    local_base_path_offset_unicode = common_path_suffix_offset + len(ansi_suffix)
    common_path_suffix_offset_unicode = local_base_path_offset_unicode + len(unicode_path)
    link_info_size = common_path_suffix_offset_unicode + len(unicode_suffix)

    link_info = (
        struct.pack(
            "<IIIIIIIII",
            link_info_size,
            _LINK_INFO_HEADER_SIZE_EXTENDED,
            _LINK_INFO_FLAG_VOLUME_ID_AND_LOCAL_BASE_PATH,
            volume_id_offset,
            local_base_path_offset,
            0,  # CommonNetworkRelativeLinkOffset
            common_path_suffix_offset,
            local_base_path_offset_unicode,
            common_path_suffix_offset_unicode,
        )
        + volume_id
        + ansi_path
        + ansi_suffix
        + unicode_path
        + unicode_suffix
    )
    id_list_data = struct.pack("<H", len(id_list)) + id_list if id_list else b""
    return header + id_list_data + link_info + string_data + _TERMINAL_BLOCK


def _read_c_string(data: bytes, start: int, end: int, encoding: str, label: str) -> str:
    if start < 0 or start >= end:
        raise ValueError(f"{label} offset is outside the LinkInfo structure")
    chunk = data[start:end]
    terminator = chunk.find(b"\x00")
    if terminator < 0:
        raise ValueError(f"{label} is not NUL-terminated within the LinkInfo structure")
    return chunk[:terminator].decode(encoding, errors="replace")


def _read_utf16_string(data: bytes, start: int, end: int, label: str) -> str:
    if start < 0 or start >= end:
        raise ValueError(f"{label} offset is outside the LinkInfo structure")
    position = start
    while position + 2 <= end:
        if data[position : position + 2] == b"\x00\x00":
            return data[start:position].decode("utf-16-le")
        position += 2
    raise ValueError(f"{label} is not NUL-terminated within the LinkInfo structure")


def read_lnk_target(path: Path) -> str:
    """Parse a ``.lnk`` file and return its local base path."""
    data = _NATIVE_PATH(path).read_bytes()
    if len(data) < _LINK_HEADER_SIZE:
        raise ValueError("file is too short to be a Shell Link")
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != _LINK_HEADER_SIZE:
        raise ValueError(f"unexpected ShellLinkHeader size: {header_size:#x}")
    if data[4:20] != _LINK_CLSID:
        raise ValueError("unexpected LinkCLSID")
    flags = struct.unpack_from("<I", data, 20)[0]
    if not flags & _LINK_FLAG_HAS_LINK_INFO:
        raise ValueError("Shell Link has no LinkInfo")

    info_start = _LINK_HEADER_SIZE
    if flags & _LINK_FLAG_HAS_LINK_TARGET_ID_LIST:
        if len(data) < info_start + 2:
            raise ValueError("LinkTargetIDList is truncated")
        id_list_size = struct.unpack_from("<H", data, info_start)[0]
        info_start += 2 + id_list_size
        if info_start > len(data):
            raise ValueError("LinkTargetIDList extends past the end of the file")
    if len(data) < info_start + 4:
        raise ValueError("LinkInfo is truncated")
    link_info_size = struct.unpack_from("<I", data, info_start)[0]
    if link_info_size < _LINK_INFO_HEADER_SIZE_STANDARD:
        raise ValueError(f"LinkInfo size is too small: {link_info_size}")
    info_end = info_start + link_info_size
    if info_end > len(data):
        raise ValueError("LinkInfo extends past the end of the file")
    link_info_header_size = struct.unpack_from("<I", data, info_start + 4)[0]
    if not (
        _LINK_INFO_HEADER_SIZE_STANDARD <= link_info_header_size <= link_info_size
    ):
        raise ValueError(f"invalid LinkInfoHeaderSize: {link_info_header_size:#x}")

    volume_id_offset = struct.unpack_from("<I", data, info_start + 12)[0]
    local_base_path_offset = struct.unpack_from("<I", data, info_start + 16)[0]
    common_path_suffix_offset = struct.unpack_from("<I", data, info_start + 24)[0]
    for label, offset in (
        ("VolumeID", volume_id_offset),
        ("LocalBasePath", local_base_path_offset),
        ("CommonPathSuffix", common_path_suffix_offset),
    ):
        if offset == 0:
            continue
        if offset < link_info_header_size or offset >= link_info_size:
            raise ValueError(f"{label} offset is outside the LinkInfo structure")

    if link_info_header_size >= _LINK_INFO_HEADER_SIZE_EXTENDED:
        unicode_offset = struct.unpack_from("<I", data, info_start + 28)[0]
        unicode_suffix_offset = struct.unpack_from("<I", data, info_start + 32)[0]
        for label, offset in (
            ("LocalBasePathUnicode", unicode_offset),
            ("CommonPathSuffixUnicode", unicode_suffix_offset),
        ):
            if offset == 0:
                continue
            if offset < link_info_header_size or offset >= link_info_size:
                raise ValueError(f"{label} offset is outside the LinkInfo structure")
        if unicode_offset:
            base_path = _read_utf16_string(
                data,
                info_start + unicode_offset,
                info_end,
                "LocalBasePathUnicode",
            )
            suffix = ""
            if unicode_suffix_offset:
                suffix = _read_utf16_string(
                    data,
                    info_start + unicode_suffix_offset,
                    info_end,
                    "CommonPathSuffixUnicode",
                )
            return base_path + suffix

    if not local_base_path_offset:
        raise ValueError("LinkInfo has no local base path")
    encoding = "mbcs" if sys.platform == "win32" else "cp1252"

    def read_paths(enc: str) -> str:
        base_path = _read_c_string(
            data,
            info_start + local_base_path_offset,
            info_end,
            enc,
            "LocalBasePath",
        )
        suffix = ""
        if common_path_suffix_offset:
            suffix = _read_c_string(
                data,
                info_start + common_path_suffix_offset,
                info_end,
                enc,
                "CommonPathSuffix",
            )
        return base_path + suffix

    try:
        return read_paths(encoding)
    except LookupError:
        return read_paths("cp1252")


def _try_create_windows_shortcuts(items: list[tuple[Path, Path]]) -> bool:
    """Create all shortcuts in one PowerShell call; return False on failure."""
    payload_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", delete=False
        ) as handle:
            payload_path = handle.name
            json.dump(
                [
                    {"link": str(link_path), "target": str(target_dir)}
                    for link_path, target_dir in items
                ],
                handle,
                ensure_ascii=False,
            )
        env = dict(os.environ)
        env[_PS_PAYLOAD_ENV] = payload_path

        def run_script(executable: str) -> bool:
            proc = subprocess.run(
                [
                    executable,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    _PS_SCRIPT,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            return proc.returncode == 0

        try:
            return run_script("powershell")
        except FileNotFoundError:
            if shutil.which("pwsh") is None:
                return False
        except OSError:
            return False
        try:
            return run_script("pwsh")
        except OSError:
            return False
    except OSError:
        return False
    finally:
        if payload_path is not None:
            try:
                _NATIVE_PATH(payload_path).unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Naming and manifest validation helpers
# --------------------------------------------------------------------------- #

_UNSAFE_FILENAME_CHARS = frozenset('/\\:*?"<>|')
_WINDOWS_RESERVED_NAMES = frozenset(
    ("CON", "PRN", "AUX", "NUL")
    + tuple(f"COM{index}" for index in range(1, 10))
    + tuple(f"LPT{index}" for index in range(1, 10))
)


def _sanitize_component(value: object) -> str:
    text = "" if value is None else str(value)
    cleaned = "".join(
        "_"
        if ch in _UNSAFE_FILENAME_CHARS or ord(ch) < 32 or ord(ch) == 127
        else ch
        for ch in text
    ).rstrip(" .")
    if not cleaned:
        return "entry"
    base, separator, rest = cleaned.partition(".")
    if base.rstrip(" ").upper() in _WINDOWS_RESERVED_NAMES:
        return f"{base}_{separator}{rest}"
    return cleaned


def _managed_abs(dest: Path, rel: str) -> Path:
    return dest.joinpath(*rel.split("/"))


def _validate_managed_path(dest: Path, rel: object) -> None:
    def reject(reason: str) -> ExportError:
        return ExportError(
            "export_conflict",
            f"Unsafe managed_paths entry {rel!r}: {reason}",
            detail={"path": rel},
        )

    if not isinstance(rel, str) or not rel:
        raise reject("path must be a non-empty string")
    if "\x00" in rel or "\\" in rel:
        raise reject("path must be a POSIX relative path without backslashes or NUL bytes")
    if rel.startswith("/"):
        raise reject("path must be relative")
    windows = PureWindowsPath(rel)
    if windows.drive or windows.is_absolute():
        raise reject("path must be relative")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise reject("path segments must not be empty, '.' or '..'")

    current = dest
    for part in parts[:-1]:
        current = current / part
        try:
            resolved = current.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise reject(f"cannot resolve parent directory: {exc}") from exc
        if not resolved.is_relative_to(dest):
            raise reject("path escapes the export destination")
        if current.is_symlink():
            if resolved.exists() and not resolved.is_dir():
                raise reject("parent symlink does not point to a directory")
        elif current.exists() and not current.is_dir():
            raise reject("parent path is not a directory")
        current = resolved


def _validate_managed_deletable(dest: Path, managed_paths: list[str]) -> None:
    for rel in managed_paths:
        path = _managed_abs(dest, rel)
        if path.is_symlink():
            continue
        if path.exists():
            if path.is_file() and path.suffix.lower() == ".lnk":
                continue
            raise ExportError(
                "export_conflict",
                f"Managed path {rel!r} is not a symlink or .lnk file; refusing to delete it",
                detail={"path": rel},
            )


def _load_sync_manifest(dest: Path) -> list[str]:
    manifest_path = dest / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise ExportError(
            "export_conflict",
            "Existing manifest.json is a symlink; refusing to refresh export",
        )
    if not manifest_path.exists() or not manifest_path.is_file():
        raise ExportError(
            "export_conflict",
            "Export directory is not empty and has no valid manifest.json; refusing to refresh it",
        )
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ExportError(
            "export_conflict",
            "Existing manifest.json is unreadable or invalid JSON; refusing to refresh it",
            detail={"error": str(exc)},
        ) from exc
    if not isinstance(data, dict):
        raise ExportError(
            "export_conflict",
            "Existing manifest.json must be a JSON object; refusing to refresh it",
        )
    schema = data.get("schema")
    if type(schema) is not int or schema != EXPORT_SCHEMA_VERSION:
        raise ExportError(
            "export_conflict",
            f"Unsupported export manifest schema; expected {EXPORT_SCHEMA_VERSION}",
        )
    managed_paths = data.get("managed_paths")
    if not isinstance(managed_paths, list) or not all(
        isinstance(item, str) for item in managed_paths
    ):
        raise ExportError(
            "export_conflict",
            "Existing manifest.json has an invalid managed_paths list",
        )
    for rel in managed_paths:
        _validate_managed_path(dest, rel)
    _validate_managed_deletable(dest, managed_paths)
    return managed_paths


def _prune_empty_parents(dest: Path, path: Path) -> None:
    parent = path.parent
    while parent != dest and parent.is_relative_to(dest):
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _utc_timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _write_manifest_atomic(dest: Path, manifest: dict) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest, delete=False, mode="w", encoding="utf-8"
        ) as handle:
            tmp_path = _NATIVE_PATH(handle.name)
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_path, dest / MANIFEST_NAME)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #


def export_search_results(
    library_root: Path,
    search_payload: dict,
    destination: Path,
    *,
    sync: bool = False,
    fetch: bool = False,
    link_mode: str = "auto",
) -> dict:
    """Export one search result page as symlinks or Windows shortcuts."""
    effective_mode = resolve_link_mode(link_mode)
    lib_root = _NATIVE_PATH(library_root).resolve()
    dest = _NATIVE_PATH(destination).expanduser().resolve(strict=False)

    if dest == lib_root or dest.is_relative_to(lib_root):
        raise ExportError(
            "invalid_argument",
            "Export destination must be outside the Library checkout",
        )
    if dest.exists() and not dest.is_dir():
        raise ExportError(
            "invalid_argument",
            "Export destination exists and is not a directory",
        )

    managed_to_remove: list[str] = []
    if dest.exists() and any(dest.iterdir()):
        if not sync:
            raise ExportError(
                "export_conflict",
                "Export directory already exists and is not empty; pass --sync/--overwrite to refresh it",
            )
        managed_to_remove = _load_sync_manifest(dest)

    works = search_payload.get("works") or []
    selected: list[tuple[dict, dict]] = []
    for work in works:
        versions = work.get("versions") or []
        if not versions:
            continue
        matched_version = work.get("matched_version")
        version = None
        for candidate in versions:
            if candidate.get("entry_id") == matched_version:
                version = candidate
                break
        if version is None:
            version = versions[0]
        selected.append((work, version))

    attachment_lists: list[list[dict]] = []
    annex_paths_set: set[str] = set()
    other_paths_set: set[str] = set()
    for _, version in selected:
        attachments = [dict(item) for item in (version.get("attachments") or [])]
        attachment_lists.append(attachments)
        for attachment in attachments:
            path = attachment.get("path", "")
            if attachment.get("annex_tracked"):
                annex_paths_set.add(path)
            else:
                other_paths_set.add(path)

    annex_paths = sorted(annex_paths_set)
    local_present: dict[str, bool] = {}
    if annex_paths:
        try:
            present = annex_present_paths(lib_root, annex_paths)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            raise ExportError(
                "annex_status_failed",
                "Unable to query git-annex availability",
                detail={"error": str(exc)},
            ) from exc
        for path in annex_paths:
            local_present[path] = path in present
    for path in sorted(other_paths_set):
        local_present[path] = probe_local_present(lib_root / path)

    fetch_report: dict | None = None
    if fetch:
        missing_paths = sorted(
            path for path in annex_paths if not local_present.get(path, False)
        )
        fetch_report = {
            "requested": True,
            "attempted": len(missing_paths),
            "fetched": 0,
            "failed": 0,
            "errors": [],
        }
        if missing_paths:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(lib_root), "annex", "get", "--", *missing_paths],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError as exc:
                raise ExportError(
                    "annex_fetch_failed",
                    "Unable to run git annex get",
                    detail={"error": str(exc)},
                ) from exc
            if proc.returncode != 0:
                error_text = (proc.stderr or proc.stdout or "").strip()
                if not error_text:
                    error_text = f"git annex get failed with exit code {proc.returncode}"
                fetch_report["errors"].append(error_text)
            try:
                present_after = annex_present_paths(lib_root, missing_paths)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                raise ExportError(
                    "annex_status_failed",
                    "Unable to query git-annex availability",
                    detail={"error": str(exc)},
                ) from exc
            fetched = 0
            for path in missing_paths:
                available = path in present_after
                local_present[path] = available
                if available:
                    fetched += 1
            fetch_report["fetched"] = fetched
            fetch_report["failed"] = len(missing_paths) - fetched

    if not dest.exists():
        dest.mkdir(parents=True, exist_ok=True)

    removed_count = 0
    if sync:
        for rel in managed_to_remove:
            path = _managed_abs(dest, rel)
            if path.is_symlink() or path.exists():
                try:
                    path.unlink()
                except OSError as exc:
                    raise ExportError(
                        "export_conflict",
                        f"Unable to remove managed path {rel!r}",
                        detail={"path": rel, "error": str(exc)},
                    ) from exc
                removed_count += 1
                _prune_empty_parents(dest, path)

    link_suffix = ".lnk" if effective_mode == "shortcut" else ""
    used_names: dict[str, set[str]] = {}
    manifest_entries: list[dict] = []
    planned_links: list[tuple[Path, Path]] = []

    for index, (work, version) in enumerate(selected):
        collection = version.get("collection") or ""
        entry_id = version.get("entry_id") or ""
        safe_collection = _sanitize_component(collection)
        safe_entry = _sanitize_component(entry_id)
        used = used_names.setdefault(safe_collection.casefold(), set())
        counter = 1
        while True:
            stem = safe_entry if counter == 1 else f"{safe_entry}-{counter}"
            filename = stem + link_suffix
            link_path = dest / safe_collection / filename
            if stem.casefold() not in used and not os.path.lexists(link_path):
                break
            counter += 1
        used.add(stem.casefold())
        rel_link = f"{safe_collection}/{filename}"

        bundle = version.get("bundle") or ""
        target_dir = lib_root / bundle
        attachments_out: list[dict] = []
        missing_attachments: list[str] = []
        for attachment in attachment_lists[index]:
            item = dict(attachment)
            path_value = item.get("path", "")
            available = local_present.get(path_value, False)
            item["local_content"] = "present" if available else "missing"
            if not available:
                missing_attachments.append(path_value)
            attachments_out.append(item)

        extra = version.get("extra") if isinstance(version.get("extra"), dict) else {}
        metadata_path = extra.get("metadata_path")
        if not metadata_path:
            metadata_path = f"{bundle}/metadata.json" if bundle else None
        manifest_entries.append(
            {
                "work_id": work.get("work_id") or version.get("work_id") or "",
                "entry_id": entry_id,
                "collection": collection,
                "kind": version.get("kind"),
                "title": version.get("title"),
                "bundle": bundle,
                "revision": version.get("revision"),
                "tags": version.get("tags") or [],
                "authors": version.get("authors") or [],
                "published": version.get("published"),
                "captured": version.get("captured"),
                "record_path": version.get("record_path"),
                "metadata_path": metadata_path,
                "link_path": rel_link,
                "target_path": str(target_dir),
                "link_type": effective_mode,
                "attachments": attachments_out,
                "missing_attachments": missing_attachments,
            }
        )
        planned_links.append((link_path, target_dir))

    shortcut_items: list[tuple[Path, Path]] = []
    for link_path, target_dir in planned_links:
        try:
            link_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ExportError(
                "export_conflict",
                f"Unable to create export directory {link_path.parent}",
                detail={"error": str(exc)},
            ) from exc
        if effective_mode == "symlink":
            os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        else:
            shortcut_items.append((link_path, target_dir))

    if shortcut_items:
        if os.name == "nt":
            if not _try_create_windows_shortcuts(shortcut_items):
                for link_path, target_dir in shortcut_items:
                    link_path.write_bytes(
                        build_lnk_bytes(str(target_dir), is_directory=True)
                    )
        else:
            for link_path, target_dir in shortcut_items:
                link_path.write_bytes(build_lnk_bytes(str(target_dir), is_directory=True))

    managed_paths = sorted(entry["link_path"] for entry in manifest_entries)
    manifest: dict = {
        "schema": EXPORT_SCHEMA_VERSION,
        "exported_at": _utc_timestamp(),
        "library_root": str(lib_root),
        "library_revision": (search_payload.get("index") or {}).get(
            "library_revision"
        ),
        "link_mode": effective_mode,
        "query": {
            **(search_payload.get("query") or {}),
            "limit": search_payload.get("limit"),
            "offset": search_payload.get("offset"),
        },
        "total_works": search_payload.get("total_works", len(works)),
        "exported_count": len(manifest_entries),
        "managed_paths": managed_paths,
        "entries": manifest_entries,
    }
    if fetch_report is not None:
        manifest["fetch"] = fetch_report

    _write_manifest_atomic(dest, manifest)

    missing_attachment_count = sum(
        len(entry["missing_attachments"]) for entry in manifest_entries
    )
    summary: dict = {
        "destination": str(dest),
        "manifest_path": str(dest / MANIFEST_NAME),
        "link_mode": effective_mode,
        "exported_count": len(manifest_entries),
        "removed_count": removed_count,
        "missing_attachment_count": missing_attachment_count,
        "total_works": manifest["total_works"],
        "managed_paths": managed_paths,
    }
    if fetch_report is not None:
        summary["fetch"] = fetch_report
    return summary
