"""Tests for the search-result export engine."""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from annex_library import export as export_mod
from annex_library.catalog import probe_local_present
from annex_library.export import (
    EXPORT_SCHEMA_VERSION,
    MANIFEST_NAME,
    ExportError,
    build_lnk_bytes,
    export_search_results,
    read_lnk_target,
    resolve_link_mode,
)
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import annex_lib_search

from tests.fixtures import (
    clone_fixture,
    drop_annex_content,
    is_windows_symlink_privilege_error,
)

WILEY_DOI = "10.1002/smll.202311661"
WORK_ID = "travaglini-conductive-heme-nanowires"
WILEY_ENTRY_ID = "DOI-10.1002_smll.202311661"
ARXIV_ENTRY_ID = "DOI-10.48550_arXiv.2310.10042"
WILEY_BUNDLE = f"DOI/{WILEY_ENTRY_ID}"
WILEY_PDF = (
    f"{WILEY_BUNDLE}/Small - 2024 - Travaglini - Fabrication of "
    "Electronically Conductive Protein%E2%80%90Heme Nanowires.pdf"
)
WILEY_PNG = f"{WILEY_BUNDLE}/assets/fig3a_nyquist.png"
LINK_CLSID = bytes.fromhex("0114020000000000C000000000000046")

_INDEX_COUNTER = itertools.count()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _read_manifest(dest: Path) -> dict:
    return json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))


def _skip_if_windows_symlink_denied(exc: OSError) -> None:
    if sys.platform == "win32" and is_windows_symlink_privilege_error(exc):
        pytest.skip(f"Windows symlink privilege unavailable: {exc}")


def _export_with_symlinks(*args, **kwargs) -> dict:
    try:
        return export_search_results(*args, **kwargs)
    except OSError as exc:
        if kwargs.get("link_mode") == "symlink":
            _skip_if_windows_symlink_denied(exc)
        raise


def _symlink_or_skip(*args, **kwargs) -> None:
    try:
        os.symlink(*args, **kwargs)
    except OSError as exc:
        _skip_if_windows_symlink_denied(exc)
        raise


def _assert_exported_link(
    dest: Path, rel: str, link_mode: str, expected_target: Path | None = None
) -> None:
    if link_mode == "shortcut":
        link = dest / f"{rel}.lnk"
        assert link.is_file() and not link.is_symlink()
        if expected_target is not None:
            assert read_lnk_target(link) == str(expected_target.resolve())
    else:
        link = dest / rel
        assert link.is_symlink()
        if expected_target is not None:
            assert link.resolve() == expected_target.resolve()


def _lnk_info_start(data: bytes) -> int:
    offset = 0x4C
    flags = struct.unpack_from("<I", data, 20)[0]
    if flags & 0x01:
        id_list_size = struct.unpack_from("<H", data, offset)[0]
        offset += 2 + id_list_size
    return offset


def _payload_for(library: Path, tmp_path: Path, **kwargs) -> dict:
    index_path = tmp_path / f"index-{next(_INDEX_COUNTER)}.sqlite3"
    manager = IndexManager(index=Index(index_path, library), watch=False)
    manager.start()
    try:
        return annex_lib_search(manager, **kwargs)
    finally:
        manager.stop()


def _synthetic_version(
    entry_id: str,
    *,
    collection: str = "DOI",
    bundle: str | None = None,
    attachments: list[dict] | None = None,
    **overrides,
) -> dict:
    bundle = bundle if bundle is not None else f"{collection}/{entry_id}"
    version = {
        "entry_id": entry_id,
        "collection": collection,
        "kind": "paper",
        "bundle": bundle,
        "record_path": f"{bundle}/summary.md",
        "revision": "rev-" + entry_id,
        "revision_kind": "metadata",
        "title": "Title " + entry_id,
        "doi": "",
        "work_id": "work-" + entry_id,
        "version_type": "journal-article",
        "journal": "Journal",
        "published": "2024-01-01",
        "captured": "2026-11-09",
        "tags": ["tag"],
        "authors": ["Author"],
        "identifiers": {},
        "extra": {"metadata_path": f"{bundle}/metadata.json"},
        "attachments": attachments or [],
    }
    version.update(overrides)
    return version


def _synthetic_payload(versions: list[dict]) -> dict:
    works = [
        {
            "work_id": version.get("work_id") or version["entry_id"],
            "matched_version": version["entry_id"],
            "versions": [version],
        }
        for version in versions
    ]
    return {
        "query": {"text": "synthetic"},
        "total_works": len(works),
        "limit": 20,
        "offset": 0,
        "works": works,
        "index": {"library_revision": "abc123"},
    }


@contextlib.contextmanager
def _os_name(name: str):
    original = os.name
    os.name = name
    try:
        yield
    finally:
        os.name = original


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "fixture")
    env.setdefault("GIT_AUTHOR_EMAIL", "fixture@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "fixture")
    env.setdefault("GIT_COMMITTER_EMAIL", "fixture@example.test")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc


# --------------------------------------------------------------------------- #
# Symlink export
# --------------------------------------------------------------------------- #


def test_symlink_export_links_only_matched_version(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    assert payload["works"][0]["matched_version"] == WILEY_ENTRY_ID
    assert {v["entry_id"] for v in payload["works"][0]["versions"]} == {
        WILEY_ENTRY_ID,
        ARXIV_ENTRY_ID,
    }

    lib_root = fixture_library.resolve()
    dest = tmp_path / "Export"
    summary = _export_with_symlinks(
        fixture_library, payload, dest, link_mode="symlink"
    )

    assert summary["destination"] == str(dest.resolve())
    assert summary["manifest_path"] == str(dest.resolve() / MANIFEST_NAME)
    assert summary["link_mode"] == "symlink"
    assert summary["exported_count"] == 1
    assert summary["removed_count"] == 0
    assert summary["missing_attachment_count"] == 0
    assert summary["total_works"] == 1
    assert summary["managed_paths"] == [f"DOI/{WILEY_ENTRY_ID}"]
    assert "fetch" not in summary

    link = dest / "DOI" / WILEY_ENTRY_ID
    assert link.is_symlink()
    assert os.readlink(link) == str(lib_root / WILEY_BUNDLE)
    assert link.resolve() == (lib_root / WILEY_BUNDLE)
    assert not (dest / "DOI" / ARXIV_ENTRY_ID).exists()
    assert (link / "metadata.json").is_file()
    assert (link / "summary.md").read_text(encoding="utf-8").startswith(
        "# Fabrication of Electronically Conductive"
    )
    assert (link / WILEY_PDF.removeprefix(WILEY_BUNDLE + "/")).is_file()
    assert (link / WILEY_PNG.removeprefix(WILEY_BUNDLE + "/")).is_file()

    manifest = _read_manifest(dest)
    assert manifest["schema"] == EXPORT_SCHEMA_VERSION
    assert manifest["exported_at"].endswith("Z")
    assert manifest["library_root"] == str(lib_root)
    assert manifest["library_revision"] == payload["index"]["library_revision"]
    assert manifest["link_mode"] == "symlink"
    assert manifest["query"] == {
        **payload["query"],
        "limit": payload["limit"],
        "offset": payload["offset"],
    }
    assert manifest["total_works"] == 1
    assert manifest["exported_count"] == 1
    assert manifest["managed_paths"] == [f"DOI/{WILEY_ENTRY_ID}"]
    assert "fetch" not in manifest

    entry = manifest["entries"][0]
    assert entry["work_id"] == WORK_ID
    assert entry["entry_id"] == WILEY_ENTRY_ID
    assert entry["collection"] == "DOI"
    assert entry["kind"] == "paper"
    assert entry["title"].startswith("Fabrication of Electronically Conductive")
    assert entry["bundle"] == WILEY_BUNDLE
    assert entry["revision"]
    assert "gamma-prefoldin" in entry["tags"]
    assert "Lorenzo Travaglini" in entry["authors"]
    assert entry["published"] == "2024-04-10"
    assert entry["captured"] == "2026-11-09"
    assert entry["record_path"] == f"{WILEY_BUNDLE}/summary.md"
    assert entry["metadata_path"] == f"{WILEY_BUNDLE}/metadata.json"
    assert entry["link_path"] == f"DOI/{WILEY_ENTRY_ID}"
    assert entry["target_path"] == str(lib_root / WILEY_BUNDLE)
    assert entry["link_type"] == "symlink"
    assert entry["missing_attachments"] == []
    attachments = {item["path"]: item for item in entry["attachments"]}
    assert set(attachments) == {WILEY_PDF, WILEY_PNG}
    assert all(item["local_content"] == "present" for item in attachments.values())


def test_symlink_export_follows_matched_version_for_preprint(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, tags=["preprint", "gamma-prefoldin"])
    assert payload["works"][0]["matched_version"] == ARXIV_ENTRY_ID

    dest = tmp_path / "Export"
    summary = _export_with_symlinks(
        fixture_library, payload, dest, link_mode="symlink"
    )

    assert summary["managed_paths"] == [f"DOI/{ARXIV_ENTRY_ID}"]
    arxiv_link = dest / "DOI" / ARXIV_ENTRY_ID
    assert arxiv_link.is_symlink()
    assert arxiv_link.resolve() == (
        fixture_library.resolve() / f"DOI/{ARXIV_ENTRY_ID}"
    )
    assert not (dest / "DOI" / WILEY_ENTRY_ID).exists()
    assert (arxiv_link / "metadata.json").is_file()
    assert (arxiv_link / "arxiv-notes.md").is_file()


def test_symlink_export_multiple_works(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, collection="Misc")
    assert len(payload["works"]) == 2

    dest = tmp_path / "Export"
    summary = _export_with_symlinks(
        fixture_library, payload, dest, link_mode="symlink"
    )

    assert summary["exported_count"] == 2
    assert len(summary["managed_paths"]) == 2
    for version in (work["versions"][0] for work in payload["works"]):
        link = dest / "Misc" / version["entry_id"]
        assert link.is_symlink()
        assert (link / "metadata.json").is_file()
        assert (link / "summary.md").is_file()


def test_export_falls_back_to_first_version_when_matched_version_is_missing(
    tmp_path: Path,
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    first = _synthetic_version("first", bundle="DOI/b1")
    second = _synthetic_version("second", bundle="DOI/b2")
    (lib / "DOI" / "b1").mkdir(parents=True)
    (lib / "DOI" / "b2").mkdir(parents=True)
    payload = {
        "query": {"text": "synthetic"},
        "total_works": 1,
        "limit": 20,
        "offset": 0,
        "works": [
            {
                "work_id": "work-first",
                "matched_version": "does-not-exist",
                "versions": [first, second],
            }
        ],
        "index": {"library_revision": "abc123"},
    }

    dest = tmp_path / "Export"
    summary = _export_with_symlinks(lib, payload, dest, link_mode="symlink")

    assert summary["managed_paths"] == ["DOI/first"]
    assert (dest / "DOI" / "first").is_symlink()
    assert not (dest / "DOI" / "second").exists()


# --------------------------------------------------------------------------- #
# Sanitization, collisions, and link modes
# --------------------------------------------------------------------------- #


def test_filename_sanitization_and_collision_disambiguation(
    tmp_path: Path,
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    versions = [
        _synthetic_version('a:b*c?d"e<f>g|h/i', bundle="DOI/b1"),
        _synthetic_version("a_b_c_d_e_f_g_h_i", bundle="DOI/b2"),
        _synthetic_version("trail. . ", bundle="DOI/b3"),
        _synthetic_version("trail", bundle="DOI/b4"),
        _synthetic_version("...", bundle="DOI/b5"),
        _synthetic_version("tab\there\x7f", bundle="DOI/b6"),
        _synthetic_version("same", collection="Other", bundle="Other/b7"),
    ]
    for version in versions:
        (lib / version["bundle"]).mkdir(parents=True)

    dest = tmp_path / "Export"
    summary = _export_with_symlinks(
        lib, _synthetic_payload(versions), dest, link_mode="symlink"
    )

    expected = [
        "DOI/a_b_c_d_e_f_g_h_i",
        "DOI/a_b_c_d_e_f_g_h_i-2",
        "DOI/entry",
        "DOI/tab_here_",
        "DOI/trail",
        "DOI/trail-2",
        "Other/same",
    ]
    assert summary["managed_paths"] == sorted(expected)
    for rel in expected:
        assert (dest / rel).is_symlink(), rel
    manifest = _read_manifest(dest)
    assert manifest["managed_paths"] == sorted(expected)
    assert [entry["link_path"] for entry in manifest["entries"]] == [
        "DOI/a_b_c_d_e_f_g_h_i",
        "DOI/a_b_c_d_e_f_g_h_i-2",
        "DOI/trail",
        "DOI/trail-2",
        "DOI/entry",
        "DOI/tab_here_",
        "Other/same",
    ]
    assert manifest["entries"][0]["collection"] == "DOI"
    assert manifest["entries"][6]["collection"] == "Other"
    assert manifest["entries"][6]["entry_id"] == "same"


def test_shortcut_collision_preserves_lnk_suffix(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    versions = [
        _synthetic_version("dup", bundle="DOI/b1"),
        _synthetic_version("dup", bundle="DOI/b2"),
        _synthetic_version("dup", bundle="DOI/b3"),
        _synthetic_version("bad:name", bundle="DOI/b4"),
    ]
    for version in versions:
        (lib / version["bundle"]).mkdir(parents=True)

    dest = tmp_path / "Export"
    summary = export_search_results(
        lib, _synthetic_payload(versions), dest, link_mode="shortcut"
    )

    assert summary["managed_paths"] == sorted(
        ["DOI/dup.lnk", "DOI/dup-2.lnk", "DOI/dup-3.lnk", "DOI/bad_name.lnk"]
    )
    for rel, bundle in [
        ("DOI/dup.lnk", "DOI/b1"),
        ("DOI/dup-2.lnk", "DOI/b2"),
        ("DOI/dup-3.lnk", "DOI/b3"),
        ("DOI/bad_name.lnk", "DOI/b4"),
    ]:
        link = dest / rel
        assert link.is_file() and not link.is_symlink()
        assert read_lnk_target(link) == str((lib / bundle).resolve())


def test_resolve_link_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_mod.os, "name", "posix")
    assert resolve_link_mode() == "symlink"
    assert resolve_link_mode("auto") == "symlink"
    assert resolve_link_mode("symlink") == "symlink"
    assert resolve_link_mode("shortcut") == "shortcut"

    monkeypatch.setattr(export_mod.os, "name", "nt")
    assert resolve_link_mode() == "shortcut"
    assert resolve_link_mode("auto") == "shortcut"

    with pytest.raises(ExportError) as error:
        resolve_link_mode("hardlink")
    assert error.value.code == "invalid_argument"
    assert error.value.detail == {}


# --------------------------------------------------------------------------- #
# .lnk writer and reader
# --------------------------------------------------------------------------- #


def test_build_lnk_bytes_header_and_link_info_structure() -> None:
    target = r"C:\资料\Library\DOI\测试论文\📄"
    data = build_lnk_bytes(target)

    assert struct.unpack_from("<I", data, 0)[0] == 0x4C
    assert data[4:20] == LINK_CLSID
    assert struct.unpack_from("<I", data, 20)[0] == 0x93
    assert struct.unpack_from("<I", data, 24)[0] == 0x10
    assert data[28:52] == b"\x00" * 24
    assert struct.unpack_from("<I", data, 52)[0] == 0
    assert struct.unpack_from("<i", data, 56)[0] == 0
    assert struct.unpack_from("<I", data, 60)[0] == 1
    assert struct.unpack_from("<H", data, 64)[0] == 0
    assert struct.unpack_from("<H", data, 66)[0] == 0
    assert struct.unpack_from("<I", data, 68)[0] == 0
    assert struct.unpack_from("<I", data, 72)[0] == 0
    assert data[-4:] == b"\x00\x00\x00\x00"

    id_list_size = struct.unpack_from("<H", data, 76)[0]
    assert id_list_size > 0
    assert data[78:80] == b"\x14\x00"
    info_start = _lnk_info_start(data)
    assert info_start == 76 + 2 + id_list_size
    (
        info_size,
        info_header_size,
        info_flags,
        volume_offset,
        ansi_offset,
        network_offset,
        suffix_offset,
        unicode_offset,
        unicode_suffix_offset,
    ) = struct.unpack_from("<IIIIIIIII", data, info_start)
    assert info_header_size == 0x24
    assert info_flags == 0x01
    assert volume_offset == 0x24
    assert network_offset == 0
    assert info_start + info_size <= len(data)

    volume_size, drive_type, serial, label_offset = struct.unpack_from(
        "<IIII", data, info_start + volume_offset
    )
    assert (volume_size, drive_type, serial, label_offset) == (0x11, 3, 0, 0x10)
    assert (
        data[info_start + volume_offset + 16 : info_start + volume_offset + 17]
        == b"\x00"
    )

    ansi_bytes = data[info_start + ansi_offset : info_start + suffix_offset]
    assert ansi_bytes.endswith(b"\x00")
    ansi_encoding = "mbcs" if sys.platform == "win32" else "cp1252"
    ansi_text = ansi_bytes[:-1].decode(ansi_encoding, errors="replace")
    assert "?" in ansi_text
    assert data[info_start + suffix_offset : info_start + suffix_offset + 1] == b"\x00"

    unicode_bytes = data[
        info_start + unicode_offset : info_start + unicode_suffix_offset
    ]
    assert unicode_bytes.endswith(b"\x00\x00")
    assert unicode_bytes[:-2].decode("utf-16-le") == target
    assert (
        data[
            info_start
            + unicode_suffix_offset : info_start
            + unicode_suffix_offset
            + 2
        ]
        == b"\x00\x00"
    )
    assert ansi_offset == volume_offset + volume_size
    assert suffix_offset == ansi_offset + len(ansi_bytes)
    assert unicode_offset == suffix_offset + 1
    assert unicode_suffix_offset == unicode_offset + len(unicode_bytes)
    assert info_size == unicode_suffix_offset + 2

    string_start = info_start + info_size
    count = struct.unpack_from("<H", data, string_start)[0]
    expected_units = len(target.encode("utf-16-le")) // 2
    assert count == expected_units
    assert (
        data[string_start + 2 : string_start + 2 + count * 2].decode("utf-16-le")
        == target
    )
    assert string_start + 2 + count * 2 == len(data) - 4


def test_build_lnk_bytes_file_attributes_and_working_directory() -> None:
    target = r"C:\docs\paper.pdf"
    data = build_lnk_bytes(target, is_directory=False)
    assert struct.unpack_from("<I", data, 24)[0] == 0x20
    info_start = _lnk_info_start(data)
    info_size = struct.unpack_from("<I", data, info_start)[0]
    string_start = info_start + info_size
    count = struct.unpack_from("<H", data, string_start)[0]
    working_dir = data[string_start + 2 : string_start + 2 + count * 2].decode(
        "utf-16-le"
    )
    assert working_dir == r"C:\docs"
    assert data[-4:] == b"\x00\x00\x00\x00"


def test_read_lnk_target_round_trip_and_cjk(tmp_path: Path) -> None:
    target = r"C:\资料\Library\DOI\测试论文"
    lnk_path = tmp_path / "unicode.lnk"
    lnk_path.write_bytes(build_lnk_bytes(target))
    assert read_lnk_target(lnk_path) == target

    file_target = r"C:\docs\paper.pdf"
    file_lnk = tmp_path / "file.lnk"
    file_lnk.write_bytes(build_lnk_bytes(file_target, is_directory=False))
    assert read_lnk_target(file_lnk) == file_target


def test_build_lnk_bytes_rejects_empty_and_nul() -> None:
    with pytest.raises(ValueError):
        build_lnk_bytes("")
    with pytest.raises(ValueError):
        build_lnk_bytes("C:\\bad\x00path")


def test_build_lnk_bytes_omits_working_directory_when_too_long(tmp_path: Path) -> None:
    target = "C:\\" + "x" * 70000
    data = build_lnk_bytes(target)
    assert struct.unpack_from("<I", data, 20)[0] == 0x82
    info_size = struct.unpack_from("<I", data, 76)[0]
    assert len(data) == 76 + info_size + 4
    assert data[-4:] == b"\x00\x00\x00\x00"

    lnk_path = tmp_path / "long.lnk"
    lnk_path.write_bytes(data)
    assert read_lnk_target(lnk_path) == target


def test_read_lnk_target_rejects_malformed_files(tmp_path: Path) -> None:
    valid = build_lnk_bytes(r"C:\Library\DOI\bundle")
    cases = []
    cases.append(b"")
    cases.append(valid[:50])
    cases.append(b"\x00" * 4 + valid[4:])
    cases.append(valid[:4] + b"\x00" * 16 + valid[20:])
    cases.append(valid[:20] + struct.pack("<I", 0) + valid[24:])
    cases.append(valid[:76] + struct.pack("<H", len(valid)) + valid[78:])
    info_start = _lnk_info_start(valid)
    cases.append(
        valid[:info_start]
        + struct.pack("<I", len(valid) + 100)
        + valid[info_start + 4 :]
    )
    for index, data in enumerate(cases):
        path = tmp_path / f"bad-{index}.lnk"
        path.write_bytes(data)
        with pytest.raises(ValueError):
            read_lnk_target(path)


def test_shortcut_export_writes_valid_lnk_files(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    summary = export_search_results(
        fixture_library, payload, dest, link_mode="shortcut"
    )

    assert summary["link_mode"] == "shortcut"
    assert summary["managed_paths"] == [f"DOI/{WILEY_ENTRY_ID}.lnk"]
    link = dest / "DOI" / f"{WILEY_ENTRY_ID}.lnk"
    assert link.is_file() and not link.is_symlink()
    assert read_lnk_target(link) == str(
        fixture_library.resolve() / WILEY_BUNDLE
    )
    manifest = _read_manifest(dest)
    assert manifest["link_mode"] == "shortcut"
    assert manifest["entries"][0]["link_type"] == "shortcut"
    assert manifest["entries"][0]["link_path"] == f"DOI/{WILEY_ENTRY_ID}.lnk"


# --------------------------------------------------------------------------- #
# Windows PowerShell batch path
# --------------------------------------------------------------------------- #


def _windows_shortcut_fixture(tmp_path: Path) -> tuple[Path, dict]:
    lib = tmp_path / "lib"
    lib.mkdir()
    versions = [
        _synthetic_version("one", bundle="DOI/b1"),
        _synthetic_version("two", bundle="DOI/b2"),
    ]
    for version in versions:
        (lib / version["bundle"]).mkdir(parents=True)
    return lib, _synthetic_payload(versions)


def test_windows_powershell_batch_uses_json_payload_without_shell_interpolation(
    tmp_path: Path,
) -> None:
    lib, payload = _windows_shortcut_fixture(tmp_path)
    dest = tmp_path / "Export"
    calls: list[tuple[list[str], dict]] = []
    payloads: list[list[dict]] = []
    payload_paths: list[Path] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        env = kwargs["env"]
        payload_path = Path(env[export_mod._PS_PAYLOAD_ENV])
        payload_paths.append(payload_path)
        payloads.append(json.loads(payload_path.read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(cmd, 1, "", "powershell failed")

    with mock.patch.object(export_mod.subprocess, "run", fake_run), _os_name("nt"):
        summary = export_search_results(
            lib, payload, dest, link_mode="shortcut"
        )

    assert summary["link_mode"] == "shortcut"
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[0] == "powershell"
    assert kwargs.get("shell", False) is False
    joined = " ".join(str(part) for part in cmd)
    assert "CreateShortcut" in joined
    assert "WScript.Shell" in joined
    assert "ConvertFrom-Json" in joined
    assert str(dest.resolve()) not in joined
    assert str((lib / "DOI/b1").resolve()) not in joined
    assert str((lib / "DOI/b2").resolve()) not in joined
    assert payloads == [
        [
            {
                "link": str(dest.resolve() / "DOI" / "one.lnk"),
                "target": str(lib.resolve() / "DOI/b1"),
            },
            {
                "link": str(dest.resolve() / "DOI" / "two.lnk"),
                "target": str(lib.resolve() / "DOI/b2"),
            },
        ]
    ]
    assert all(not path.exists() for path in payload_paths)
    for name, bundle in [("one", "DOI/b1"), ("two", "DOI/b2")]:
        link = dest / "DOI" / f"{name}.lnk"
        assert link.is_file()
        assert read_lnk_target(link) == str(lib.resolve() / bundle)


def test_windows_powershell_success_does_not_fall_back(tmp_path: Path) -> None:
    lib, payload = _windows_shortcut_fixture(tmp_path)
    dest = tmp_path / "Export"
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        env = kwargs["env"]
        payload_path = Path(env[export_mod._PS_PAYLOAD_ENV])
        items = json.loads(payload_path.read_text(encoding="utf-8"))
        for item in items:
            link = Path(item["link"])
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_bytes(b"powershell-created")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fail_build(*args, **kwargs):
        raise AssertionError("build_lnk_bytes fallback must not run on success")

    with mock.patch.object(export_mod.subprocess, "run", fake_run), mock.patch.object(
        export_mod, "build_lnk_bytes", fail_build
    ), _os_name("nt"):
        export_search_results(lib, payload, dest, link_mode="shortcut")

    assert len(calls) == 1
    assert (dest / "DOI" / "one.lnk").read_bytes() == b"powershell-created"
    assert (dest / "DOI" / "two.lnk").read_bytes() == b"powershell-created"


def test_windows_powershell_oserror_falls_back_to_lnk_writer(tmp_path: Path) -> None:
    lib, payload = _windows_shortcut_fixture(tmp_path)
    dest = tmp_path / "Export"
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        raise FileNotFoundError("powershell is unavailable")

    with mock.patch.object(export_mod.subprocess, "run", fake_run), _os_name("nt"):
        summary = export_search_results(
            lib, payload, dest, link_mode="shortcut"
        )

    assert len(calls) == 1
    assert summary["exported_count"] == 2
    for name, bundle in [("one", "DOI/b1"), ("two", "DOI/b2")]:
        link = dest / "DOI" / f"{name}.lnk"
        assert link.is_file()
        assert read_lnk_target(link) == str(lib.resolve() / bundle)


# --------------------------------------------------------------------------- #
# Local attachment probing and fetch
# --------------------------------------------------------------------------- #


def test_missing_annex_attachment_is_reported_honestly(
    tmp_path: Path, fixture_library: Path
) -> None:
    library = clone_fixture(fixture_library, tmp_path / "Library")
    drop_annex_content(library, WILEY_PDF)
    assert probe_local_present(library / WILEY_PDF) is False
    payload = _payload_for(library, tmp_path, doi=WILEY_DOI)

    dest = tmp_path / "Export"
    summary = _export_with_symlinks(library, payload, dest, link_mode="symlink")

    link = dest / "DOI" / WILEY_ENTRY_ID
    assert link.is_symlink()
    assert (link / "metadata.json").is_file()
    manifest = _read_manifest(dest)
    entry = manifest["entries"][0]
    by_path = {item["path"]: item["local_content"] for item in entry["attachments"]}
    assert by_path[WILEY_PDF] == "missing"
    assert by_path[WILEY_PNG] == "present"
    assert entry["missing_attachments"] == [WILEY_PDF]
    assert summary["missing_attachment_count"] == 1
    assert "fetch" not in manifest
    assert "fetch" not in summary


def test_non_annex_attachments_are_probed_on_disk(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    (lib / "DOI" / "b1").mkdir(parents=True)
    (lib / "DOI" / "b1" / "notes.md").write_text("hello", encoding="utf-8")
    version = _synthetic_version(
        "entry1",
        bundle="DOI/b1",
        attachments=[
            {
                "path": "DOI/b1/notes.md",
                "name": "notes.md",
                "role": "document",
                "annex_tracked": False,
            },
            {
                "path": "DOI/b1/missing.md",
                "name": "missing.md",
                "role": "document",
                "annex_tracked": False,
            },
        ],
    )
    payload = _synthetic_payload([version])
    dest = tmp_path / "Export"
    summary = export_search_results(lib, payload, dest)

    manifest = _read_manifest(dest)
    entry = manifest["entries"][0]
    by_path = {item["path"]: item["local_content"] for item in entry["attachments"]}
    assert by_path["DOI/b1/notes.md"] == "present"
    assert by_path["DOI/b1/missing.md"] == "missing"
    assert entry["missing_attachments"] == ["DOI/b1/missing.md"]
    assert summary["missing_attachment_count"] == 1


def test_annex_probe_failure_raises_export_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    version = _synthetic_version(
        "entry1",
        bundle="DOI/b1",
        attachments=[
            {
                "path": "DOI/b1/a.pdf",
                "name": "a.pdf",
                "role": "document",
                "annex_tracked": True,
            }
        ],
    )
    payload = _synthetic_payload([version])

    def boom(root, paths):
        raise subprocess.CalledProcessError(1, ["git", "annex", "find"])

    monkeypatch.setattr(export_mod, "annex_present_paths", boom)
    with pytest.raises(ExportError) as error:
        export_search_results(lib, payload, tmp_path / "Export")
    assert error.value.code == "annex_status_failed"
    assert not (tmp_path / "Export").exists()


def test_annex_fetch_oserror_raises_export_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    version = _synthetic_version(
        "entry1",
        bundle="DOI/b1",
        attachments=[
            {
                "path": "DOI/b1/a.pdf",
                "name": "a.pdf",
                "role": "document",
                "annex_tracked": True,
            }
        ],
    )
    payload = _synthetic_payload([version])
    monkeypatch.setattr(export_mod, "annex_present_paths", lambda root, paths: set())

    def boom(*args, **kwargs):
        raise FileNotFoundError("git is unavailable")

    monkeypatch.setattr(export_mod.subprocess, "run", boom)
    with pytest.raises(ExportError) as error:
        export_search_results(lib, payload, tmp_path / "Export", fetch=True)
    assert error.value.code == "annex_fetch_failed"
    assert not (tmp_path / "Export").exists()


def test_fetch_gets_missing_annex_content_and_updates_manifest(
    tmp_path: Path, fixture_library: Path
) -> None:
    library = clone_fixture(fixture_library, tmp_path / "Library")
    store = tmp_path / "store"
    store.mkdir()
    _git(
        library,
        "annex",
        "initremote",
        "storage",
        "type=directory",
        f"directory={store}",
        "encryption=none",
    )
    _git(library, "annex", "copy", "--to", "storage", "--", WILEY_PDF)
    drop_annex_content(library, WILEY_PDF)
    assert probe_local_present(library / WILEY_PDF) is False

    payload = _payload_for(library, tmp_path, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    summary = export_search_results(library, payload, dest, fetch=True)

    assert summary["fetch"] == {
        "requested": True,
        "attempted": 1,
        "fetched": 1,
        "failed": 0,
        "errors": [],
    }
    manifest = _read_manifest(dest)
    assert manifest["fetch"] == summary["fetch"]
    entry = manifest["entries"][0]
    pdf = next(item for item in entry["attachments"] if item["path"] == WILEY_PDF)
    assert pdf["local_content"] == "present"
    assert entry["missing_attachments"] == []
    assert summary["missing_attachment_count"] == 0
    assert probe_local_present(library / WILEY_PDF) is True


def test_fetch_partial_failure_records_failed_and_errors(
    tmp_path: Path, fixture_library: Path
) -> None:
    library = clone_fixture(fixture_library, tmp_path / "Library")
    store = tmp_path / "store"
    store.mkdir()
    _git(
        library,
        "annex",
        "initremote",
        "storage",
        "type=directory",
        f"directory={store}",
        "encryption=none",
    )
    _git(library, "annex", "copy", "--to", "storage", "--", WILEY_PDF)
    drop_annex_content(library, WILEY_PDF)
    drop_annex_content(library, WILEY_PNG)
    assert probe_local_present(library / WILEY_PDF) is False
    assert probe_local_present(library / WILEY_PNG) is False

    payload = _payload_for(library, tmp_path, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    summary = export_search_results(library, payload, dest, fetch=True)

    report = summary["fetch"]
    assert report["requested"] is True
    assert report["attempted"] == 2
    assert report["fetched"] == 1
    assert report["failed"] == 1
    assert report["errors"]
    assert any(error.strip() for error in report["errors"])

    manifest = _read_manifest(dest)
    assert manifest["fetch"] == report
    entry = manifest["entries"][0]
    by_path = {item["path"]: item["local_content"] for item in entry["attachments"]}
    assert by_path[WILEY_PDF] == "present"
    assert by_path[WILEY_PNG] == "missing"
    assert entry["missing_attachments"] == [WILEY_PNG]
    assert summary["missing_attachment_count"] == 1
    _assert_exported_link(
        dest,
        f"DOI/{WILEY_ENTRY_ID}",
        summary["link_mode"],
        library / WILEY_BUNDLE,
    )


def test_fetch_unfetchable_attachment_fails_gracefully(
    tmp_path: Path, fixture_library: Path
) -> None:
    library = clone_fixture(fixture_library, tmp_path / "Library")
    drop_annex_content(library, WILEY_PDF)
    payload = _payload_for(library, tmp_path, doi=WILEY_DOI)

    dest = tmp_path / "Export"
    summary = export_search_results(library, payload, dest, fetch=True)

    report = summary["fetch"]
    assert report["requested"] is True
    assert report["attempted"] == 1
    assert report["fetched"] == 0
    assert report["failed"] == 1
    assert report["errors"]
    entry = _read_manifest(dest)["entries"][0]
    assert entry["missing_attachments"] == [WILEY_PDF]
    _assert_exported_link(
        dest,
        f"DOI/{WILEY_ENTRY_ID}",
        summary["link_mode"],
        library / WILEY_BUNDLE,
    )


# --------------------------------------------------------------------------- #
# Destination safety and sync validation
# --------------------------------------------------------------------------- #


def test_destination_safety_checks(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, fixture_library)
    assert error.value.code == "invalid_argument"

    inside = fixture_library / "nested" / "export"
    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, inside)
    assert error.value.code == "invalid_argument"
    assert not inside.exists()

    existing_file = tmp_path / "existing-file"
    existing_file.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, existing_file)
    assert error.value.code == "invalid_argument"
    assert existing_file.read_text(encoding="utf-8") == "not a directory"

    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    marker = non_empty / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, non_empty)
    assert error.value.code == "export_conflict"
    assert "already exists and is not empty" in str(error.value)
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not (non_empty / MANIFEST_NAME).exists()


def test_sync_refreshes_links_preserves_user_files_and_prunes_dirs(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    wiley_payload = annex_lib_search(manager, doi=WILEY_DOI)
    isbn_payload = annex_lib_search(manager, collection="ISBN")
    isbn_version = isbn_payload["works"][0]["versions"][0]
    isbn_link_rel = f"ISBN/{isbn_version['entry_id']}"

    dest = tmp_path / "Export"
    first = _export_with_symlinks(
        fixture_library, wiley_payload, dest, link_mode="symlink"
    )
    assert first["managed_paths"] == [f"DOI/{WILEY_ENTRY_ID}"]
    assert (dest / "DOI" / WILEY_ENTRY_ID).is_symlink()

    user_file = dest / "README-user.txt"
    user_file.write_text("keep me", encoding="utf-8")
    personal = dest / "personal"
    personal.mkdir()
    personal_file = personal / "keep.md"
    personal_file.write_text("personal", encoding="utf-8")

    second = _export_with_symlinks(
        fixture_library, isbn_payload, dest, sync=True, link_mode="symlink"
    )

    assert second["removed_count"] == 1
    assert second["exported_count"] == 1
    assert second["managed_paths"] == [isbn_link_rel]
    assert not (dest / "DOI").exists()
    assert (dest / isbn_link_rel).is_symlink()
    assert user_file.read_text(encoding="utf-8") == "keep me"
    assert personal_file.read_text(encoding="utf-8") == "personal"
    manifest = _read_manifest(dest)
    assert manifest["managed_paths"] == [isbn_link_rel]
    assert manifest["exported_count"] == 1


def test_sync_preserves_user_file_inside_collection_directory(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    _export_with_symlinks(fixture_library, payload, dest, link_mode="symlink")
    user_file = dest / "DOI" / "my-note.txt"
    user_file.write_text("mine", encoding="utf-8")

    summary = _export_with_symlinks(
        fixture_library, payload, dest, sync=True, link_mode="symlink"
    )

    assert summary["removed_count"] == 1
    assert (dest / "DOI" / WILEY_ENTRY_ID).is_symlink()
    assert user_file.read_text(encoding="utf-8") == "mine"


def test_sync_removes_managed_lnk_files(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    export_search_results(fixture_library, payload, dest, link_mode="shortcut")
    old_lnk = dest / "DOI" / f"{WILEY_ENTRY_ID}.lnk"
    assert old_lnk.is_file()

    summary = export_search_results(
        fixture_library, payload, dest, sync=True, link_mode="shortcut"
    )

    assert summary["removed_count"] == 1
    assert old_lnk.is_file()
    assert read_lnk_target(old_lnk) == str(
        fixture_library.resolve() / WILEY_BUNDLE
    )


@pytest.mark.parametrize(
    "manifest_content",
    [
        None,
        "{not json",
        "[]",
        json.dumps({"schema": 2, "managed_paths": []}),
        json.dumps({"schema": "1", "managed_paths": []}),
        json.dumps({"schema": 1, "managed_paths": "not-a-list"}),
        json.dumps({"schema": 1, "managed_paths": [123]}),
        json.dumps({"schema": 1, "managed_paths": ["../escape"]}),
        json.dumps({"schema": 1, "managed_paths": ["DOI/../escape"]}),
        json.dumps({"schema": 1, "managed_paths": ["DOI//escape"]}),
        json.dumps({"schema": 1, "managed_paths": ["DOI\\escape"]}),
        json.dumps({"schema": 1, "managed_paths": ["/absolute/path"]}),
        json.dumps({"schema": 1, "managed_paths": ["DOI/\x00bad"]}),
        json.dumps({"schema": 1, "managed_paths": ["."]}),
    ],
)
def test_sync_rejects_invalid_manifest_without_deleting(
    fixture_library: Path,
    manager: IndexManager,
    tmp_path: Path,
    manifest_content: str | None,
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    dest.mkdir()
    marker = dest / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    if manifest_content is not None:
        (dest / MANIFEST_NAME).write_text(manifest_content, encoding="utf-8")

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, dest, sync=True)

    assert error.value.code == "export_conflict"
    assert marker.read_text(encoding="utf-8") == "keep"
    assert (dest / MANIFEST_NAME).exists() == (manifest_content is not None)


def test_sync_rejects_symlink_manifest(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    dest.mkdir()
    (dest / "keep.txt").write_text("keep", encoding="utf-8")
    outside = tmp_path / "outside-manifest.json"
    outside.write_text(
        json.dumps({"schema": 1, "managed_paths": []}), encoding="utf-8"
    )
    _symlink_or_skip(str(outside), str(dest / MANIFEST_NAME))

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, dest, sync=True)

    assert error.value.code == "export_conflict"
    assert (dest / MANIFEST_NAME).is_symlink()


def test_sync_rejects_parent_symlink_escaping_destination(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("victim", encoding="utf-8")
    _symlink_or_skip(str(outside), str(dest / "escape"))
    (dest / MANIFEST_NAME).write_text(
        json.dumps({"schema": 1, "managed_paths": ["escape/victim.txt"]}),
        encoding="utf-8",
    )

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, dest, sync=True)

    assert error.value.code == "export_conflict"
    assert victim.read_text(encoding="utf-8") == "victim"
    assert (dest / "escape").is_symlink()


def test_sync_rejects_regular_non_lnk_file_before_deleting_anything(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    (dest / "DOI").mkdir(parents=True)
    old_link = dest / "DOI" / "old-link"
    _symlink_or_skip(str(tmp_path / "somewhere"), str(old_link))
    precious = dest / "DOI" / "data.txt"
    precious.write_text("precious", encoding="utf-8")
    (dest / MANIFEST_NAME).write_text(
        json.dumps(
            {"schema": 1, "managed_paths": ["DOI/old-link", "DOI/data.txt"]}
        ),
        encoding="utf-8",
    )

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, dest, sync=True)

    assert error.value.code == "export_conflict"
    assert old_link.is_symlink()
    assert precious.read_text(encoding="utf-8") == "precious"
    assert (dest / MANIFEST_NAME).exists()


def test_sync_rejects_directory_in_managed_paths(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    folder = dest / "DOI" / "folder"
    folder.mkdir(parents=True)
    (dest / MANIFEST_NAME).write_text(
        json.dumps({"schema": 1, "managed_paths": ["DOI/folder"]}),
        encoding="utf-8",
    )

    with pytest.raises(ExportError) as error:
        export_search_results(fixture_library, payload, dest, sync=True)

    assert error.value.code == "export_conflict"
    assert folder.is_dir()


# --------------------------------------------------------------------------- #
# Atomic manifest write
# --------------------------------------------------------------------------- #


def test_manifest_write_is_atomic_and_cleans_temp_files(
    fixture_library: Path, manager: IndexManager, tmp_path: Path
) -> None:
    payload = annex_lib_search(manager, doi=WILEY_DOI)
    dest = tmp_path / "Export"
    _export_with_symlinks(fixture_library, payload, dest, link_mode="symlink")
    assert {item.name for item in dest.iterdir()} == {"DOI", MANIFEST_NAME}
    assert _read_manifest(dest)["schema"] == EXPORT_SCHEMA_VERSION

    failing_dest = tmp_path / "Export-failing"
    with mock.patch.object(
        export_mod.os, "replace", side_effect=OSError("simulated failure")
    ):
        with pytest.raises(OSError):
            _export_with_symlinks(
                fixture_library, payload, failing_dest, link_mode="symlink"
            )

    assert not (failing_dest / MANIFEST_NAME).exists()
    assert [item for item in failing_dest.iterdir() if item.name != "DOI"] == []
