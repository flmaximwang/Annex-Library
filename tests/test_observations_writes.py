"""Generic ``$append`` array patching and ``staged_files`` support in save/edit.

These tests exercise a real git + git-annex Biota fixture built from
``presets/biota/Plants.json``: saving a species with EXIF-bearing JPEG
attachments, appending to any top-level array field with
``{"<field>": {"$append": ...}}`` (including ``observations``, ``visits``,
``quotes``, ``tags`` and scalar arrays) alongside new staged images, GPS search
(``bbox`` and ``near`` + ``radius_km``), validation rejection, idempotent
replay, CLI flags and an end-to-end rebuild.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from annex_library import cli
from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import (
    ToolError,
    annex_lib_check,
    annex_lib_edit,
    annex_lib_save,
    annex_lib_search,
)
from tests.fixtures import _run, _write, _write_json

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANTS_PRESET = REPO_ROOT / "presets" / "biota" / "Plants.json"
WRITES_SOURCE = REPO_ROOT / "src" / "annex_library" / "writes.py"

pytestmark = pytest.mark.skipif(
    shutil.which("git-annex") is None, reason="git-annex is required for annex staging tests"
)

BUNDLE = "Plants/ginkgo-biloba"
ENTRY_ID = "PL-ginkgo-biloba"
META_PATH = f"{BUNDLE}/metadata.json"

# Taizhou, Zhejiang and Hangzhou, Zhejiang — two sightings of one species.
TAIZHOU = (28.675619, 121.431817)
HANGZHOU = (30.2741, 120.1551)

TAIZHOU_BBOX = {"lat_min": 28.0, "lat_max": 29.0, "lon_min": 121.0, "lon_max": 122.0}
HANGZHOU_BBOX = {"lat_min": 30.0, "lat_max": 31.0, "lon_min": 120.0, "lon_max": 121.0}
ELSEWHERE_BBOX = {"lat_min": 10.0, "lat_max": 11.0, "lon_min": 10.0, "lon_max": 11.0}


def _jpeg_with_exif(
    marker: str,
    *,
    date_time_original: str = "2018:04:05 09:30:00",
    gps: str = "N28.675619 E121.431817",
) -> bytes:
    """Minimal JPEG bytes carrying an EXIF APP1 segment (SOI..APP1..EOI)."""
    payload = (
        f"Exif\x00\x00MM\x00*\x00\x00\x00\x08"
        f"DateTimeOriginal={date_time_original};GPS={gps};marker={marker}"
    ).encode("ascii")
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + app1 + b"\xff\xdb\x00\x04\x00\x00" + marker.encode("ascii") + b"\xff\xd9"


def _observation(**overrides: object) -> dict:
    observation: dict[str, object] = {
        "date": "2018-04-05",
        "lat": TAIZHOU[0],
        "lon": TAIZHOU[1],
        "alt_m": 12.5,
        "gps_raw": "28°40'32.23\"N 121°25'54.54\"E",
        "asset": "assets/IMG_2018.jpeg",
        "source": "plantnet",
        "score": 0.3965,
        "place": "Taizhou, Zhejiang, China",
        # Unknown fields must be preserved, never rejected.
        "notes": "street tree in full leaf",
        "observer": "Ada Lovelace",
        "custom_nested": {"k": "v"},
    }
    observation.update(overrides)
    return observation


def _fields(**overrides: object) -> dict:
    fields: dict[str, object] = {
        "collection": "Plants",
        "id": "ginkgo-biloba",
        "title": "Ginkgo biloba",
        "captured": "2026-05-01",
        "stage": "library",
        "tags": ["Biota/Plants/Ginkgo"],
        "observations": [_observation()],
        "custom_top": {"note": "kept"},
    }
    fields.update(overrides)
    return fields


def _plants_config() -> dict:
    doc = json.loads(PLANTS_PRESET.read_text(encoding="utf-8"))
    return {
        "schema": doc["schema"],
        "format": doc["format"],
        "collections": copy.deepcopy(doc["collections"]),
    }


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "Library"
    root.mkdir()
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", "* annex.largefiles=nothing\n*.jpeg annex.largefiles=anything\n")
    _write_json(root, "config.json", _plants_config())
    _write(root, "README.md", "# Biota fixture\n")
    _run(root, "annex", "init", "-q")
    _run(root, "add", ".gitattributes", "config.json", "README.md")
    _run(root, "commit", "-qm", "fixture: biota config")
    return root


@pytest.fixture()
def writer(tmp_path: Path):
    root = _repo(tmp_path)
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    try:
        yield manager
    finally:
        manager.stop()


def _head(root: Path) -> str:
    return _run(root, "rev-parse", "HEAD").stdout.strip()


def _status(root: Path) -> str:
    return _run(root, "status", "--porcelain", "--untracked-files=all").stdout


def _revision(root: Path) -> str:
    """Git blob revision of ``metadata.json`` (what search returns as revision)."""
    data = (root / META_PATH).read_bytes()
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def _version(writer: IndexManager) -> dict:
    found = annex_lib_search(writer, collection="Plants")
    assert found["total_works"] == 1
    return found["works"][0]["versions"][0]


# --------------------------------------------------------------------------- #
# Save with observations + EXIF JPEG in staged_files
# --------------------------------------------------------------------------- #


def test_save_preserves_observations_unknown_fields_and_exif_jpeg(
    writer: IndexManager, tmp_path: Path
) -> None:
    root = writer.index.library_root
    img1 = tmp_path / "IMG_2018.jpeg"
    jpeg = _jpeg_with_exif("IMG_2018")
    img1.write_bytes(jpeg)
    metadata = _fields()

    saved = annex_lib_save(
        writer,
        metadata=metadata,
        staged_files=[str(img1)],
        request_id="biota-save-1",
    )
    assert saved["status"] == "committed"
    assert saved["bundle"] == BUNDLE
    assert saved["metadata_path"] == META_PATH
    attachment = f"{BUNDLE}/assets/IMG_2018.jpeg"
    assert (root / attachment).is_file()
    # The annexed content is byte-for-byte the staged JPEG (EXIF untouched).
    assert (root / attachment).read_bytes() == jpeg
    assert _run(root, "annex", "lookupkey", "--", attachment).stdout.strip()
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    expected = {key: value for key, value in metadata.items() if key != "collection"}
    assert stored == expected
    assert stored["observations"][0]["notes"] == "street tree in full leaf"
    assert stored["observations"][0]["custom_nested"] == {"k": "v"}
    assert stored["custom_top"] == {"note": "kept"}

    # GPS search finds the species via bbox and near+radius_km.
    by_bbox = annex_lib_search(writer, bbox=TAIZHOU_BBOX)
    assert by_bbox["total_works"] == 1
    version = by_bbox["works"][0]["versions"][0]
    assert version["entry_id"] == ENTRY_ID
    assert len(version["extra"]["observations"]) == 1
    assert version["extra"]["observations"][0]["lat"] == TAIZHOU[0]
    assert version["extra"]["observations"][0]["notes"] == "street tree in full leaf"
    assert any(a["path"] == attachment for a in version["attachments"])

    by_near = annex_lib_search(writer, near=f"{TAIZHOU[0]},{TAIZHOU[1]}", radius_km=1.0)
    assert by_near["total_works"] == 1
    assert by_near["works"][0]["versions"][0]["entry_id"] == ENTRY_ID
    assert annex_lib_search(writer, bbox=HANGZHOU_BBOX)["total_works"] == 0


def test_save_unknown_fields_do_not_error_and_check_is_ok(writer: IndexManager, tmp_path: Path) -> None:
    img1 = tmp_path / "IMG_2018.jpeg"
    img1.write_bytes(_jpeg_with_exif("IMG_2018"))
    saved = annex_lib_save(
        writer,
        metadata=_fields(observations=[_observation(habitat="roadside", extra_nested={"a": [1, 2]})]),
        staged_files=[str(img1)],
        request_id="biota-save-unknown",
    )
    assert saved["status"] == "committed"
    checked = annex_lib_check(writer, path=BUNDLE)
    assert checked["ok"] is True, checked["diagnostics"]


# --------------------------------------------------------------------------- #
# Edit: $append observation(s) + staged EXIF JPEG, replay, replacement
# --------------------------------------------------------------------------- #


def test_edit_appends_observation_with_staged_exif_jpeg_atomically_and_searches_on(
    writer: IndexManager, tmp_path: Path
) -> None:
    root = writer.index.library_root
    img1 = tmp_path / "IMG_2018.jpeg"
    img1.write_bytes(_jpeg_with_exif("IMG_2018"))
    img2 = tmp_path / "IMG_3042.jpeg"
    img2_bytes = _jpeg_with_exif(
        "IMG_3042", date_time_original="2018:05:06 17:45:00", gps="N30.274100 E120.155100"
    )
    img2.write_bytes(img2_bytes)

    annex_lib_save(writer, metadata=_fields(), staged_files=[str(img1)], request_id="biota-save-1")
    old_head = _head(root)

    obs2 = _observation(
        date="2018-05-06",
        lat=HANGZHOU[0],
        lon=HANGZHOU[1],
        alt_m=7.0,
        gps_raw="30°16'26.76\"N 120°09'18.36\"E",
        asset="assets/IMG_3042.jpeg",
        source="plantnet",
        score=0.5123,
        place="Hangzhou, Zhejiang, China",
        notes="campus avenue",
    )
    append_args = dict(
        path=BUNDLE,
        field_updates={"observations": {"$append": obs2}},
        staged_files=[str(img2)],
        request_id="biota-edit-1",
    )
    first_revision = _version(writer)["revision"]
    edited = annex_lib_edit(writer, revision=first_revision, **append_args)
    assert edited["status"] == "committed"
    assert edited["commit_sha"] != old_head
    attachment = f"{BUNDLE}/assets/IMG_3042.jpeg"
    assert (root / attachment).read_bytes() == img2_bytes

    # metadata.json and the new asset land in ONE atomic commit.
    committed = sorted(
        _run(root, "show", "--format=", "--name-only", edited["commit_sha"]).stdout.splitlines()
    )
    assert committed == sorted([META_PATH, attachment])

    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert [o["date"] for o in stored["observations"]] == ["2018-04-05", "2018-05-06"]
    assert stored["observations"][1]["lat"] == HANGZHOU[0]
    assert stored["observations"][1]["notes"] == "campus avenue"
    # Unknown top-level and per-observation fields survive the edit.
    assert stored["custom_top"] == {"note": "kept"}
    assert stored["observations"][0]["custom_nested"] == {"k": "v"}

    # The species is found at BOTH locations, with both observations and attachments.
    for bbox in (TAIZHOU_BBOX, HANGZHOU_BBOX):
        found = annex_lib_search(writer, bbox=bbox)
        assert found["total_works"] == 1
        version = found["works"][0]["versions"][0]
        assert len(version["extra"]["observations"]) == 2
        paths = {a["path"] for a in version["attachments"]}
        assert {f"{BUNDLE}/assets/IMG_2018.jpeg", attachment} <= paths
    for near in (TAIZHOU, HANGZHOU):
        found = annex_lib_search(writer, near=f"{near[0]},{near[1]}", radius_km=5.0)
        assert found["total_works"] == 1
        assert found["works"][0]["versions"][0]["entry_id"] == ENTRY_ID
    assert annex_lib_search(writer, bbox=ELSEWHERE_BBOX)["total_works"] == 0

    # Idempotent replay with the same request_id returns replayed=True and the same commit.
    replay = annex_lib_edit(writer, revision=first_revision, **append_args)
    assert replay["replayed"] is True
    assert replay["commit_sha"] == edited["commit_sha"]

    # Same request_id with a different payload is a conflict.
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            revision=first_revision,
            path=BUNDLE,
            field_updates={"observations": {"$append": obs2}},
            request_id="biota-edit-1",
        )
    assert caught.value.code == "conflict"

    # Same attachment name with different bytes conflicts and changes nothing.
    before_head = _head(root)
    status_before = _status(root)
    different = tmp_path / "conflict" / "IMG_3042.jpeg"
    different.parent.mkdir()
    different.write_bytes(_jpeg_with_exif("IMG_3042", date_time_original="1999:01:01 00:00:00"))
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"observations": {"$append": obs2}},
            staged_files=[str(different)],
            request_id="biota-edit-conflict",
        )
    assert caught.value.code == "conflict"
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert (root / attachment).read_bytes() == img2_bytes


def test_edit_append_list_creates_and_extends_observations(
    writer: IndexManager, tmp_path: Path
) -> None:
    root = writer.index.library_root
    img1 = tmp_path / "IMG_2018.jpeg"
    img1.write_bytes(_jpeg_with_exif("IMG_2018"))
    metadata = _fields()
    del metadata["observations"]
    saved = annex_lib_save(writer, metadata=metadata, staged_files=[str(img1)], request_id="biota-save-no-obs")
    assert saved["status"] == "committed"
    assert "observations" not in json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert annex_lib_search(writer, bbox=TAIZHOU_BBOX)["total_works"] == 0

    # Appending to a record with no prior observations creates a one-element list.
    obs1 = _observation()
    created = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"observations": {"$append": obs1}},
        request_id="biota-append-create",
    )
    assert created["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["observations"] == [obs1]
    assert annex_lib_search(writer, bbox=TAIZHOU_BBOX)["total_works"] == 1

    # Appending a list of observations extends the list in order.
    obs2 = _observation(date="2018-05-06", lat=HANGZHOU[0], lon=HANGZHOU[1], asset="assets/IMG_3042.jpeg")
    obs3 = _observation(date="2018-09-01", lat=TAIZHOU[0], lon=TAIZHOU[1], asset="assets/IMG_3.jpeg")
    appended = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"observations": {"$append": [obs2, obs3]}},
        request_id="biota-append-list",
    )
    assert appended["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert [o["date"] for o in stored["observations"]] == ["2018-04-05", "2018-05-06", "2018-09-01"]
    assert [o["asset"] for o in stored["observations"]] == [
        "assets/IMG_2018.jpeg",
        "assets/IMG_3042.jpeg",
        "assets/IMG_3.jpeg",
    ]
    assert annex_lib_search(writer, near=f"{HANGZHOU[0]},{HANGZHOU[1]}", radius_km=5.0)["total_works"] == 1

    # Full-list replacement still works and drops the old GPS point from the index.
    replaced = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"observations": [obs1]},
        request_id="biota-replace",
    )
    assert replaced["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["observations"] == [obs1]
    assert annex_lib_search(writer, bbox=TAIZHOU_BBOX)["total_works"] == 1
    assert annex_lib_search(writer, bbox=HANGZHOU_BBOX)["total_works"] == 0
    assert annex_lib_search(writer, near=f"{HANGZHOU[0]},{HANGZHOU[1]}", radius_km=5.0)["total_works"] == 0


# --------------------------------------------------------------------------- #
# Validation rejection on save and edit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "observations",
    [
        [_observation(lat=91)],
        [_observation(lat=-91)],
        [_observation(lon=181)],
        [_observation(lon=-181)],
        [_observation(lat=28.6, lon=None)],
        [_observation(lat=None, lon=121.4)],
        [_observation(date="2026-02-30")],
        [_observation(date="2026/05/01")],
    ],
    ids=[
        "lat-91",
        "lat-minus-91",
        "lon-181",
        "lon-minus-181",
        "lon-missing",
        "lat-missing",
        "date-feb-30",
        "date-slash",
    ],
)
def test_save_and_edit_reject_invalid_observations_without_changes(
    writer: IndexManager, observations: list[dict]
) -> None:
    root = writer.index.library_root
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_save(writer, metadata=_fields(observations=observations), request_id="bad-save")
    assert caught.value.code == "validation_failed"
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert not (root / META_PATH).exists()

    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"observations": observations},
            request_id="bad-edit",
        )
    assert caught.value.code == "validation_failed"
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert json.loads((root / META_PATH).read_text(encoding="utf-8"))["observations"] == [_observation()]


@pytest.mark.parametrize(
    "field_updates",
    [
        {"observations": {"$append": None}},
        {"observations": {"$append": _observation(), "extra": 1}},
        {"visits": {"$append": {"place": "Taizhou"}, "note": "x"}},
    ],
    ids=[
        "append-null",
        "append-extra-key",
        "append-extra-key-any-field",
    ],
)
def test_edit_rejects_invalid_append_payloads_without_changes(
    writer: IndexManager, field_updates: dict
) -> None:
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates=field_updates,
            request_id="bad-append",
        )
    assert caught.value.code == "validation_failed"
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert json.loads((root / META_PATH).read_text(encoding="utf-8"))["observations"] == [_observation()]


def test_edit_append_invalid_observation_object_is_validation_failed(writer: IndexManager) -> None:
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"observations": {"$append": _observation(lat=91)}},
            request_id="bad-append-value",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == "metadata.gps.invalid" for d in diagnostics)
    assert _head(root) == before_head
    assert _status(root) == status_before


def test_edit_append_when_existing_observations_is_not_a_list_fails(writer: IndexManager) -> None:
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    # Replace observations with a malformed (non-list) value in a committed fixture record.
    data = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    data["observations"] = {"broken": True}
    _write_json(root, META_PATH, data)
    _run(root, "add", META_PATH)
    _run(root, "commit", "-qm", "fixture: malformed observations")
    writer.refresh_now()

    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"observations": {"$append": _observation()}},
            request_id="append-onto-non-list",
        )
    assert caught.value.code == "validation_failed"
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert json.loads((root / META_PATH).read_text(encoding="utf-8"))["observations"] == {"broken": True}


@pytest.mark.parametrize("existing", ["not-a-list", {"broken": True}, 7])
def test_edit_append_when_existing_field_is_not_a_list_fails(
    writer: IndexManager, existing: object
) -> None:
    """Appending onto a non-list value fails for any field, not just observations."""
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    data = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    data["visits"] = existing
    _write_json(root, META_PATH, data)
    _run(root, "add", META_PATH)
    _run(root, "commit", "-qm", "fixture: non-list visits")
    writer.refresh_now()

    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"visits": {"$append": {"place": "Taizhou"}}},
            request_id="append-onto-non-list-field",
        )
    assert caught.value.code == "validation_failed"
    assert "Existing visits must be a JSON list before appending" in str(caught.value)
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert json.loads((root / META_PATH).read_text(encoding="utf-8"))["visits"] == existing


def test_edit_observations_enforces_validation_even_with_pre_existing_error(
    writer: IndexManager,
) -> None:
    """Pre-existing generic GPS errors are re-checked when the field is edited.

    A record with a pre-existing matching validation error must not silently
    accept a new ``observations`` value that is also invalid.
    """
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    data = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    data["observations"] = [_observation(lat=91)]
    _write_json(root, META_PATH, data)
    _run(root, "add", META_PATH)
    _run(root, "commit", "-qm", "fixture: pre-existing invalid observation")
    writer.refresh_now()

    before_head = _head(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"observations": [_observation(lon=181)]},
            request_id="edit-pre-existing-error",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(
        d["rule"] == "metadata.gps.invalid"
        and "observations[0].lon" in d["message"]
        for d in diagnostics
    )
    assert _head(root) == before_head


def test_edit_without_staged_files_replays_legacy_request_id(writer: IndexManager) -> None:
    """A request_id committed without staged_files keeps its exact payload digest."""
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="legacy-save")
    legacy_revision = _version(writer)["revision"]
    first = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=legacy_revision,
        field_updates={"tags": ["Biota/Plants/Ginkgo", "verified"]},
        request_id="legacy-edit",
    )
    assert first["status"] == "committed"
    replay = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=legacy_revision,
        field_updates={"tags": ["Biota/Plants/Ginkgo", "verified"]},
        request_id="legacy-edit",
    )
    assert replay["replayed"] is True
    assert replay["commit_sha"] == first["commit_sha"]
    # Staging a file changes the payload digest, so a mismatched replay is a conflict.
    img = writer.index.library_root.parent / "extra.jpeg"
    img.write_bytes(_jpeg_with_exif("extra"))
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=legacy_revision,
            field_updates={"tags": ["Biota/Plants/Ginkgo", "verified"]},
            staged_files=[str(img)],
            request_id="legacy-edit",
        )
    assert caught.value.code == "conflict"


# --------------------------------------------------------------------------- #
# Generic $append on arbitrary top-level array fields
# --------------------------------------------------------------------------- #


def test_writes_module_has_no_observations_hardcoding() -> None:
    source = WRITES_SOURCE.read_text(encoding="utf-8")
    assert "observations" not in source


def test_edit_append_generic_object_array_visits_with_gps_and_staged_file(
    writer: IndexManager, tmp_path: Path
) -> None:
    """An arbitrary object array (``visits``) accepts one item or a list, with GPS search."""
    root = writer.index.library_root
    img1 = tmp_path / "visit_zhangjiajie.jpeg"
    img1.write_bytes(_jpeg_with_exif("visit_1"))
    visit1 = {
        "date": "2022-06-01",
        "lat": TAIZHOU[0],
        "lon": TAIZHOU[1],
        "alt_m": 10.0,
        "place": "Taizhou, Zhejiang, China",
        "note": "first visit",
    }
    visit2 = {
        "date": "2023-07-02",
        "lat": HANGZHOU[0],
        "lon": HANGZHOU[1],
        "place": "Hangzhou, Zhejiang, China",
    }
    # Save without any visits array, then append a single object.
    metadata = _fields()
    del metadata["observations"]
    annex_lib_save(writer, metadata=metadata, request_id="generic-save")

    appended = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"visits": {"$append": visit1}},
        staged_files=[str(img1)],
        request_id="generic-append-single",
    )
    assert appended["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["visits"] == [visit1]
    assert any(a["path"] == f"{BUNDLE}/assets/visit_zhangjiajie.jpeg" for a in _version(writer)["attachments"])

    # Appending a list extends the object array in order.
    extended = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"visits": {"$append": [visit2]}},
        request_id="generic-append-list",
    )
    assert extended["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert [v["date"] for v in stored["visits"]] == ["2022-06-01", "2023-07-02"]

    # GPS search finds the species at both coordinates and via near+radius_km.
    for bbox in (TAIZHOU_BBOX, HANGZHOU_BBOX):
        found = annex_lib_search(writer, bbox=bbox)
        assert found["total_works"] == 1
        assert found["works"][0]["versions"][0]["entry_id"] == ENTRY_ID
    for near in (TAIZHOU, HANGZHOU):
        found = annex_lib_search(writer, near=f"{near[0]},{near[1]}", radius_km=5.0)
        assert found["total_works"] == 1
    assert annex_lib_search(writer, bbox=ELSEWHERE_BBOX)["total_works"] == 0

    # Dotted sub-field filters address the generic object array's scalar fields.
    by_place = annex_lib_search(writer, fields={"visits.place": "Hangzhou, Zhejiang, China"})
    assert by_place["total_works"] == 1
    assert by_place["works"][0]["versions"][0]["entry_id"] == ENTRY_ID
    by_note = annex_lib_search(writer, fields={"visits.note": "first visit"})
    assert by_note["total_works"] == 1
    assert annex_lib_search(writer, fields={"visits.place": "Nowhere"})["total_works"] == 0


def test_edit_append_generic_quotes_array_validates_quotes(writer: IndexManager) -> None:
    root = writer.index.library_root
    metadata = _fields()
    del metadata["observations"]
    annex_lib_save(writer, metadata=metadata, request_id="quotes-save")

    valid_quote = {
        "currency": "CNY",
        "unit_price": 1200.0,
        "spec": "100x50 mm aluminum plate",
        "tax_included": True,
        "quoted_date": "2026-01-15",
        "source": "Shenzhen print shop",
        "valid_until": "2099-01-01",
    }
    appended = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"quotes": {"$append": valid_quote}},
        request_id="quotes-append-valid",
    )
    assert appended["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["quotes"] == [valid_quote]

    before_head = _head(root)
    status_before = _status(root)
    invalid_quote = {**valid_quote, "currency": "rmb"}
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"quotes": {"$append": invalid_quote}},
            request_id="quotes-append-invalid",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(
        d["rule"] == "metadata.quotes.invalid" and "quotes[1].currency" in d["message"]
        for d in diagnostics
    )
    assert _head(root) == before_head
    assert _status(root) == status_before
    assert json.loads((root / META_PATH).read_text(encoding="utf-8"))["quotes"] == [valid_quote]


def test_edit_append_tags_cleans_and_deduplicates(writer: IndexManager) -> None:
    root = writer.index.library_root
    metadata = _fields()
    del metadata["observations"]
    annex_lib_save(writer, metadata=metadata, request_id="tags-save")

    # Whitespace inside a segment is invalid tag syntax; leading/trailing segments
    # around "/" are cleaned, and duplicates collapse.
    edited = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"tags": {"$append": " Biota / Field "}},
        request_id="tags-append-clean",
    )
    assert edited["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["tags"] == ["Biota/Plants/Ginkgo", "Biota/Field"]

    # Appending an already-present tag (in any casing/whitespace) is deduplicated.
    deduped = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"tags": {"$append": ["biota/field", "Biota/Plants/Ginkgo"]}},
        request_id="tags-append-dedupe",
    )
    assert deduped["status"] in {"committed", "unchanged"}
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["tags"] == ["Biota/Plants/Ginkgo", "Biota/Field"]


def test_edit_append_scalar_array_scores_and_keywords(writer: IndexManager) -> None:
    root = writer.index.library_root
    metadata = _fields()
    del metadata["observations"]
    annex_lib_save(writer, metadata=metadata, request_id="scalars-save")

    edited = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={
            "scores": {"$append": 42},
            "keywords": {"$append": "alpha"},
        },
        request_id="scalars-append",
    )
    assert edited["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["scores"] == [42]
    assert stored["keywords"] == ["alpha"]

    # Appending a list of scalars extends each array.
    extended = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={
            "scores": {"$append": [1, 2]},
            "keywords": {"$append": ["beta", "gamma"]},
        },
        request_id="scalars-append-list",
    )
    assert extended["status"] == "committed"
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert stored["scores"] == [42, 1, 2]
    assert stored["keywords"] == ["alpha", "beta", "gamma"]
    assert annex_lib_search(writer, fields={"keywords": "gamma"})["total_works"] == 1


def test_edit_top_level_and_nested_location_gps_validate_and_index(
    writer: IndexManager,
) -> None:
    root = writer.index.library_root
    metadata = _fields()
    del metadata["observations"]
    annex_lib_save(writer, metadata=metadata, request_id="gps-save")

    # Top-level lat/lon fields validate and populate entry_gps.
    top_edit = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"lat": TAIZHOU[0], "lon": TAIZHOU[1]},
        request_id="gps-top-valid",
    )
    assert top_edit["status"] == "committed"
    assert annex_lib_search(writer, bbox=TAIZHOU_BBOX)["total_works"] == 1

    # Nested location object validates and updates entry_gps in place.
    nested_edit = annex_lib_edit(
        writer,
        path=BUNDLE,
        revision=_version(writer)["revision"],
        field_updates={"location": {"lat": HANGZHOU[0], "lon": HANGZHOU[1], "date": "2026-05-01"}},
        request_id="gps-nested-valid",
    )
    assert nested_edit["status"] == "committed"
    assert annex_lib_search(writer, bbox=HANGZHOU_BBOX)["total_works"] == 1
    assert annex_lib_search(writer, near=f"{HANGZHOU[0]},{HANGZHOU[1]}", radius_km=5.0)["total_works"] == 1

    # Invalid nested GPS is rejected and does not touch Git HEAD or working tree.
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"location": {"lat": 91.0, "lon": HANGZHOU[1]}},
            request_id="gps-nested-invalid",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(
        d["rule"] == "metadata.gps.invalid" and "location.lat" in d["message"]
        for d in diagnostics
    )
    assert _head(root) == before_head
    assert _status(root) == status_before

    # Invalid top-level lat/lon is likewise rejected.
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={"lat": 28.0, "lon": 200.0},
            request_id="gps-top-invalid",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == "metadata.gps.invalid" and "lon" in d["message"] for d in diagnostics)
    assert _head(root) == before_head


@pytest.mark.parametrize(
    ("field_name", "bad_item", "rule"),
    [
        ("observations", {"lat": 91.0, "lon": TAIZHOU[1]}, "metadata.gps.invalid"),
        ("visits", {"date": "2026-02-30", "lat": TAIZHOU[0], "lon": TAIZHOU[1]}, "metadata.date.invalid"),
        ("locations", {"lat": TAIZHOU[0], "lon": 181.0}, "metadata.gps.invalid"),
        ("sightings", {"date": "2026/05/01", "place": "Taizhou"}, "metadata.date.invalid"),
    ],
    ids=["observations-gps", "visits-date", "locations-lon", "sightings-date"],
)
def test_edit_append_invalid_gps_or_date_in_any_array_field_is_rejected(
    writer: IndexManager, field_name: str, bad_item: dict, rule: str
) -> None:
    root = writer.index.library_root
    annex_lib_save(writer, metadata=_fields(), request_id="ok-save")
    before_head = _head(root)
    status_before = _status(root)
    with pytest.raises(ToolError) as caught:
        annex_lib_edit(
            writer,
            path=BUNDLE,
            revision=_version(writer)["revision"],
            field_updates={field_name: {"$append": bad_item}},
            request_id=f"bad-{field_name}",
        )
    assert caught.value.code == "validation_failed"
    diagnostics = caught.value.detail["diagnostics"]
    assert any(d["rule"] == rule for d in diagnostics)
    assert _head(root) == before_head
    assert _status(root) == status_before
    stored = json.loads((root / META_PATH).read_text(encoding="utf-8"))
    assert field_name not in stored or field_name == "observations"
    assert stored.get("observations") == [_observation()]


# --------------------------------------------------------------------------- #
# CLI & rebuild
# --------------------------------------------------------------------------- #


def test_cli_edit_appends_observation_with_staged_file_and_rebuild_preserves_gps(
    writer: IndexManager, tmp_path: Path, capsys
) -> None:
    root = writer.index.library_root
    index_path = tmp_path / "cli.sqlite3"
    img1 = tmp_path / "IMG_2018.jpeg"
    img1.write_bytes(_jpeg_with_exif("IMG_2018"))
    img2 = tmp_path / "IMG_3042.jpeg"
    img2.write_bytes(_jpeg_with_exif("IMG_3042", gps="N30.274100 E120.155100"))

    annex_lib_save(writer, metadata=_fields(), staged_files=[str(img1)], request_id="cli-save")

    # Appending a list preserves order and the attachment lands in assets/.
    obs2 = _observation(
        date="2018-05-06",
        lat=HANGZHOU[0],
        lon=HANGZHOU[1],
        asset="assets/IMG_3042.jpeg",
        place="Hangzhou, Zhejiang, China",
    )
    updates = json.dumps({"observations": {"$append": obs2}})
    code = cli.main(
        [
            "edit",
            "--path",
            BUNDLE,
            "--revision",
            _version(writer)["revision"],
            "--field-updates",
            updates,
            "--staged-files",
            str(img2),
            "--request-id",
            "cli-edit-append",
            "--library",
            str(root),
            "--index",
            str(index_path),
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["status"] == "committed"
    assert (root / BUNDLE / "assets" / "IMG_3042.jpeg").read_bytes() == img2.read_bytes()
    assert len(json.loads((root / META_PATH).read_text(encoding="utf-8"))["observations"]) == 2

    before = annex_lib_search(writer, bbox=HANGZHOU_BBOX)
    assert before["total_works"] == 1

    code = cli.main(["rebuild", "--library", str(root), "--index", str(index_path)])
    assert code == 0
    capsys.readouterr()

    rebuilt_manager = IndexManager(Index(index_path, root), watch=False)
    rebuilt_manager.start()
    try:
        after = annex_lib_search(rebuilt_manager, bbox=HANGZHOU_BBOX)
        near = annex_lib_search(rebuilt_manager, near=f"{HANGZHOU[0]},{HANGZHOU[1]}", radius_km=5.0)
    finally:
        rebuilt_manager.stop()
    assert after["total_works"] == 1
    assert len(after["works"][0]["versions"][0]["extra"]["observations"]) == 2
    assert near["total_works"] == 1
    assert near["works"][0]["versions"][0]["entry_id"] == ENTRY_ID
    assert annex_lib_search(writer, bbox=TAIZHOU_BBOX)["total_works"] == 1
