"""Config-driven custom collections: writes, auto IDs, edits and extraction."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path

import pytest

from annex_library.index import Index
from annex_library.metadata_extract import extract_metadata
from annex_library.refresh import IndexManager
from annex_library.spec import load_spec, parse_spec
from annex_library.validation import check_catalog
from annex_library.writes import WriteError, edit_record, save_record
from tests.fixtures import _run, _write, _write_json

DOI = "10.1002/smll.202311661"
ISBN = "978-0-306-40615-7"
TIMESTAMP_RE = re.compile(r"\d{8}T\d{6}\.\d{6}Z\Z")
UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
UUID7_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
SEQ_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{3}$")

GLOBAL_FORMAT = {
    "stage": "^library$",
    "captured": "YYYY-MM-dd",
    "published": ["YYYY-MM-dd", "^unknown$"],
}

BASE_REQUIRED = ["id", "title", "source", "captured", "stage", "tags"]

PRIMARY_COLLECTIONS = {
    "Cheatsheet": {
        "bundle": "{id}",
        "entry_id": "{id}",
        "auto_id": "{slug:40}",
        "assets_dir": "assets",
        "required": ["id", "title", "source", "url", "published", "captured", "stage", "tags"],
    },
    "Ops": {
        "bundle": "docs/{doc_id}",
        "entry_id": "{doc_id}",
        "auto_id": {"template": "{YYYY-MM-DD}-{seq:3}", "field": "doc_id"},
        "assets_dir": None,
        "required": ["doc_id", "title", "source", "captured", "stage", "tags"],
    },
    "Notes": {
        "bundle": "{id}",
        "entry_id": "{id}",
        "auto_id": "utc_timestamp",
        "assets_dir": None,
        "required": ["id", "title", "source", "captured", "stage", "tags"],
    },
    "Papers": {
        "bundle": "Paper-{doi}",
        "entry_id": "Paper-{doi}",
        "classification": "doi",
        "encode": {"doi": ["/", "_"]},
        "required": [
            "doi",
            "title",
            "source",
            "url",
            "published",
            "captured",
            "stage",
            "tags",
            "authors",
            "version_type",
        ],
    },
    "Books": {
        "bundle": "ISBN-{isbn}",
        "entry_id": "ISBN-{isbn}",
        "classification": "isbn",
        "required": ["isbn", "title", "source", "published", "captured", "stage", "tags", "authors"],
    },
}


def _config(collections: dict) -> dict:
    return {"schema": 2, "format": dict(GLOBAL_FORMAT), "collections": collections}


def _single_collection_config(
    name: str,
    template: str,
    *,
    field: str = "id",
    allow_explicit: bool | None = None,
    assets_dir: object = ...,
    bundle: str | None = None,
    entry_id: str | None = None,
    required: list[str] | None = None,
    case_insensitive: bool | None = None,
) -> dict:
    resolved_entry_id = entry_id or f"{{{field}}}"
    col: dict = {
        "bundle": bundle or resolved_entry_id,
        "entry_id": resolved_entry_id,
        "auto_id": {
            "template": template,
            "field": field,
            **({} if allow_explicit is None else {"allow_explicit": allow_explicit}),
        },
        "required": required or [field, *BASE_REQUIRED[1:]],
    }
    if assets_dir is not ...:
        col["assets_dir"] = assets_dir
    if case_insensitive is not None:
        col["case_insensitive"] = case_insensitive
    return _config({name: col})


def _make_repo(tmp_path: Path, config: dict) -> Path:
    root = tmp_path / "Library"
    root.mkdir(parents=True, exist_ok=True)
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", "*.pdf annex.largefiles=anything\n*.png annex.largefiles=anything\n")
    _write_json(root, "config.json", config)
    _write(root, "README.md", "# Custom catalog fixture\n")
    _run(root, "add", ".gitattributes", "README.md", "config.json")
    _run(root, "commit", "-qm", "fixture: custom config")
    return root


@contextmanager
def _manager(root: Path, tmp_path: Path):
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    try:
        yield manager
    finally:
        manager.stop()


def _head(root: Path) -> str:
    return _run(root, "rev-parse", "HEAD").stdout.strip()


def _meta(collection: str, **updates: object) -> dict:
    payload: dict = {
        "collection": collection,
        "title": "Custom record",
        "source": "tests",
        "url": "https://example.test/record",
        "published": "2026-01-01",
    }
    payload.update(updates)
    return payload


def _blob_revision(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _add_record(root: Path, bundle: str, fields: dict, body: str = "# Record\n") -> None:
    _write_json(root, f"{bundle}/metadata.json", fields)
    _write(root, f"{bundle}/summary.md", body)
    _run(root, "add", f"{bundle}/metadata.json", f"{bundle}/summary.md")
    _run(root, "commit", "-qm", f"fixture: add {bundle}")


# --------------------------------------------------------------------------- #
# Collection selection
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("collection", [None, "", "   ", 123])
def test_save_record_requires_explicit_collection(tmp_path: Path, collection: object) -> None:
    root = _make_repo(tmp_path, _config(PRIMARY_COLLECTIONS))
    with _manager(root, tmp_path) as manager:
        before = _head(root)
        metadata = _meta("Cheatsheet")
        metadata.pop("collection")
        if collection is not None:
            metadata["collection"] = collection
        with pytest.raises(WriteError) as caught:
            save_record(manager, metadata, None, f"missing-collection-{collection!r}")
        assert caught.value.code == "invalid_argument"
        assert str(caught.value) == "metadata.collection is required"
        assert _head(root) == before


def test_save_record_rejects_unconfigured_collection(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _config({"Cheatsheet": PRIMARY_COLLECTIONS["Cheatsheet"]}))
    with _manager(root, tmp_path) as manager:
        before = _head(root)
        metadata = _meta("Unconfigured")
        with pytest.raises(WriteError) as caught:
            save_record(manager, metadata, None, "unconfigured-collection")
        assert caught.value.code == "collection_disabled"
        assert caught.value.detail["collection"] == "Unconfigured"
        assert "Collection Unconfigured is not enabled by config.json" in str(caught.value)
        assert _head(root) == before
        assert not (root / "Unconfigured").exists()


# --------------------------------------------------------------------------- #
# Explicit IDs, auto-ID presets, replay and assets_dir
# --------------------------------------------------------------------------- #


def test_explicit_slug_id_is_allowed_when_allow_explicit_defaults_true(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _config(PRIMARY_COLLECTIONS))
    with _manager(root, tmp_path) as manager:
        metadata = _meta("Cheatsheet", id="explicit-cheatsheet", body="# Explicit\n")
        saved = save_record(manager, metadata, None, "cheatsheet-explicit")

        assert saved["status"].startswith("committed")
        assert saved["replayed"] is False
        assert saved["id"] == "explicit-cheatsheet"
        assert saved["entry_id"] == "explicit-cheatsheet"
        assert saved["bundle"] == "Cheatsheet/explicit-cheatsheet"
        assert saved["metadata_path"] == "Cheatsheet/explicit-cheatsheet/metadata.json"
        assert saved["record_path"] == "Cheatsheet/explicit-cheatsheet/summary.md"
        stored = json.loads((root / saved["metadata_path"]).read_text(encoding="utf-8"))
        assert stored["id"] == "explicit-cheatsheet"
        assert stored["title"] == "Custom record"
        assert (root / saved["record_path"]).read_text(encoding="utf-8") == "# Explicit\n"
        assert _head(root) == saved["commit_sha"]

        # Omitting the id lets the {slug:40} auto-ID template allocate one.
        generated = save_record(
            manager, _meta("Cheatsheet", title="My Cheat Sheet"), None, "cheatsheet-slug"
        )
        assert generated["id"] == "my-cheat-sheet"
        assert generated["bundle"] == "Cheatsheet/my-cheat-sheet"


@pytest.mark.parametrize(
    ("template", "pattern"),
    [
        ("utc_timestamp", TIMESTAMP_RE),
        ("uuid4", UUID4_RE),
        ("uuid7", UUID7_RE),
        ("ulid", ULID_RE),
        ("{YYYY-MM-DD}-{seq:3}", SEQ_RE),
    ],
)
def test_auto_id_presets_generate_ids(
    tmp_path: Path, template: str, pattern: re.Pattern[str]
) -> None:
    config = _single_collection_config("Autogen", template)
    root = _make_repo(tmp_path, config)
    with _manager(root, tmp_path) as manager:
        metadata = _meta("Autogen", title=f"Record for {template}")
        first = save_record(manager, metadata, None, "auto-preset-first")

        assert first["status"].startswith("committed")
        generated = first["id"]
        assert pattern.fullmatch(generated), generated
        assert first["entry_id"] == generated
        assert first["bundle"] == f"Autogen/{generated}"
        assert first["metadata_path"] == f"Autogen/{generated}/metadata.json"
        stored = json.loads((root / first["metadata_path"]).read_text(encoding="utf-8"))
        assert stored["id"] == generated

        if template == "{YYYY-MM-DD}-{seq:3}":
            second = save_record(manager, metadata, None, "auto-preset-second")
            assert first["id"].endswith("-001")
            assert second["id"].endswith("-002")
            assert first["id"].rsplit("-", 1)[0] == second["id"].rsplit("-", 1)[0]
            assert second["bundle"] == f"Autogen/{second['id']}"


def test_auto_id_allow_explicit_false_rejects_caller_supplied_id(tmp_path: Path) -> None:
    config = _config(
        {
            "Ops": {
                "bundle": "docs/{doc_id}",
                "entry_id": "{doc_id}",
                "auto_id": {
                    "template": "{YYYY-MM-DD}-{seq:3}",
                    "field": "doc_id",
                    "allow_explicit": False,
                },
                "assets_dir": None,
                "required": ["doc_id", "title", "source", "captured", "stage", "tags"],
            }
        }
    )
    root = _make_repo(tmp_path, config)
    with _manager(root, tmp_path) as manager:
        before = _head(root)
        with pytest.raises(WriteError) as caught:
            save_record(
                manager,
                _meta("Ops", doc_id="OPS-2026-0001"),
                None,
                "ops-explicit-rejected",
            )
        assert caught.value.code == "invalid_argument"
        assert "allocates doc_id automatically" in str(caught.value)
        assert "metadata.doc_id" in str(caught.value)
        assert _head(root) == before
        assert not (root / "Ops").exists()

        saved = save_record(manager, _meta("Ops"), None, "ops-auto-generated")
        assert SEQ_RE.fullmatch(saved["doc_id"])
        assert saved["doc_id"].endswith("-001")
        assert saved["entry_id"] == saved["doc_id"]
        assert saved["bundle"] == f"Ops/docs/{saved['doc_id']}"
        stored = json.loads((root / saved["metadata_path"]).read_text(encoding="utf-8"))
        assert stored["doc_id"] == saved["doc_id"]


def test_save_record_replays_auto_id_from_the_original_commit(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _single_collection_config("Notes", "uuid4"))
    with _manager(root, tmp_path) as manager:
        metadata = _meta("Notes")
        first = save_record(manager, metadata, None, "replay-auto-id")
        second = save_record(manager, metadata, None, "replay-auto-id")

        assert first["status"].startswith("committed")
        assert first["replayed"] is False
        assert second["replayed"] is True
        assert second["commit_sha"] == first["commit_sha"]
        assert second["id"] == first["id"]
        assert second["entry_id"] == first["entry_id"] == first["id"]
        assert second["bundle"] == first["bundle"]
        assert second["metadata_path"] == first["metadata_path"]
        assert _head(root) == first["commit_sha"]
        stored = json.loads((root / first["metadata_path"]).read_text(encoding="utf-8"))
        assert stored["id"] == first["id"]


def test_assets_dir_controls_attachment_location(tmp_path: Path) -> None:
    config = _config(
        {
            "WithAssets": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "auto_id": "utc_timestamp",
                "assets_dir": "assets",
                "required": BASE_REQUIRED,
            },
            "FlatAssets": {
                "bundle": "{id}",
                "entry_id": "{id}",
                "auto_id": "utc_timestamp",
                "assets_dir": None,
                "required": BASE_REQUIRED,
            },
        }
    )
    root = _make_repo(tmp_path, config)
    staged = tmp_path / "staged" / "notes.md"
    staged.parent.mkdir(parents=True)
    staged.write_text("# Attached notes\n", encoding="utf-8")
    with _manager(root, tmp_path) as manager:
        nested = save_record(
            manager, _meta("WithAssets"), [str(staged)], "assets-dir-nested"
        )
        nested_asset = f"{nested['bundle']}/assets/notes.md"
        assert nested["status"].startswith("committed")
        assert nested_asset in _run(
            root, "show", "--format=", "--name-only", nested["commit_sha"]
        ).stdout.splitlines()
        assert (root / nested_asset).read_text(encoding="utf-8") == "# Attached notes\n"

        flat = save_record(manager, _meta("FlatAssets"), [str(staged)], "assets-dir-flat")
        flat_asset = f"{flat['bundle']}/notes.md"
        assert flat["status"].startswith("committed")
        assert flat_asset in _run(
            root, "show", "--format=", "--name-only", flat["commit_sha"]
        ).stdout.splitlines()
        assert not (root / flat["bundle"] / "assets").exists()
        assert (root / flat_asset).read_text(encoding="utf-8") == "# Attached notes\n"


# --------------------------------------------------------------------------- #
# Dynamic edit immutability and editable fields
# --------------------------------------------------------------------------- #


def _edit_config() -> dict:
    return _config(
        {
            "Cheatsheet": {
                "bundle": "{slug}",
                "entry_id": "{slug}",
                "required": ["slug", "title", "source", "captured", "stage", "tags"],
            },
            "Ops": {
                "bundle": "docs/{doc_id}",
                "entry_id": "{doc_id}",
                "required": ["doc_id", "title", "source", "captured", "stage", "tags"],
            },
        }
    )


def test_edit_rejects_updates_to_custom_placeholder_fields(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _edit_config())
    _add_record(
        root,
        "Cheatsheet/my-sheet",
        {
            "slug": "my-sheet",
            "title": "My Sheet",
            "source": "manual",
            "captured": "2026-01-01",
            "stage": "library",
            "tags": [],
        },
    )
    _add_record(
        root,
        "Ops/docs/OPS-2026-0001",
        {
            "doc_id": "OPS-2026-0001",
            "title": "Runbook",
            "source": "manual",
            "captured": "2026-01-01",
            "stage": "library",
            "tags": [],
        },
    )
    with _manager(root, tmp_path) as manager:
        slug_revision = _blob_revision(root / "Cheatsheet/my-sheet/metadata.json")
        with pytest.raises(WriteError) as caught:
            edit_record(
                manager,
                "Cheatsheet/my-sheet",
                slug_revision,
                {"slug": "another-sheet"},
                "edit-placeholder-slug",
            )
        assert caught.value.code == "invalid_argument"
        assert str(caught.value) == "Catalog identifiers are fixed by the archive path"

        doc_revision = _blob_revision(root / "Ops/docs/OPS-2026-0001/metadata.json")
        with pytest.raises(WriteError) as caught:
            edit_record(
                manager,
                "Ops/docs/OPS-2026-0001",
                doc_revision,
                {"doc_id": "OPS-2026-0002"},
                "edit-placeholder-doc-id",
            )
        assert caught.value.code == "invalid_argument"
        assert str(caught.value) == "Catalog identifiers are fixed by the archive path"


def test_edit_allows_updating_non_placeholder_fields_on_custom_collection(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _edit_config())
    _add_record(
        root,
        "Cheatsheet/my-sheet",
        {
            "slug": "my-sheet",
            "title": "My Sheet",
            "source": "manual",
            "captured": "2026-01-01",
            "stage": "library",
            "tags": [],
        },
    )
    with _manager(root, tmp_path) as manager:
        revision = _blob_revision(root / "Cheatsheet/my-sheet/metadata.json")
        updated = edit_record(
            manager,
            "Cheatsheet/my-sheet",
            revision,
            {"title": "Updated Sheet"},
            "edit-custom-title",
        )
        assert updated["status"] == "committed"
        assert updated["entry_id"] == "my-sheet"
        assert updated["bundle"] == "Cheatsheet/my-sheet"
        stored = json.loads(
            (root / "Cheatsheet/my-sheet/metadata.json").read_text(encoding="utf-8")
        )
        assert stored["title"] == "Updated Sheet"
        assert stored["slug"] == "my-sheet"


# --------------------------------------------------------------------------- #
# check_catalog: unconfigured directories and case-insensitive collisions
# --------------------------------------------------------------------------- #


def test_check_catalog_ignores_unconfigured_top_level_directories(tmp_path: Path) -> None:
    config = _config(
        {
            "Cheatsheet": {
                "bundle": "{slug}",
                "entry_id": "{slug}",
                "required": ["slug", "title", "source", "captured", "stage", "tags"],
            }
        }
    )
    root = _make_repo(tmp_path, config)
    _write_json(
        root,
        "DOI/DOI-10.1000_unconfigured/metadata.json",
        {"doi": "10.1000/unconfigured", "title": "Ignored DOI"},
    )
    _write(root, "DOI/DOI-10.1000_unconfigured/summary.md", "# Ignored\n")
    _write_json(
        root,
        "Misc/20260101T000000.000000Z/metadata.json",
        {"id": "20260101T000000.000000Z", "title": "Ignored Misc"},
    )
    _write(root, "Misc/20260101T000000.000000Z/summary.md", "# Ignored\n")
    _write(root, "Random/foo/bar.txt", "not part of any collection\n")
    _run(root, "add", "DOI", "Misc", "Random")
    _run(root, "commit", "-qm", "fixture: unconfigured directories")

    _, problems = check_catalog(root, spec=load_spec(root))
    assert problems == []
    assert not [problem for problem in problems if problem["rule"] == "collection.disabled"]


def _case_collision_config(*, case_insensitive: bool) -> dict:
    return _config(
        {
            "Cheatsheet": {
                "bundle": "{id}-{slug}",
                "entry_id": "{id}",
                "case_insensitive": case_insensitive,
                "required": ["id", "slug", *BASE_REQUIRED[1:]],
            }
        }
    )


def _add_case_pair(root: Path) -> None:
    for identifier, slug in (("abc", "one"), ("ABC", "two")):
        _add_record(
            root,
            f"Cheatsheet/{identifier}-{slug}",
            {
                "id": identifier,
                "slug": slug,
                "title": f"Record {identifier}",
                "source": "manual",
                "captured": "2026-01-01",
                "stage": "library",
                "tags": [],
            },
        )


def test_check_catalog_reports_collision_for_case_insensitive_collection(tmp_path: Path) -> None:
    root = _make_repo(tmp_path, _case_collision_config(case_insensitive=True))
    _add_case_pair(root)

    _, problems = check_catalog(root, spec=load_spec(root))
    collisions = [problem for problem in problems if problem["rule"] == "identifier.collision"]
    assert {problem["path"] for problem in collisions} == {
        "Cheatsheet/abc-one/metadata.json",
        "Cheatsheet/ABC-two/metadata.json",
    }
    assert all(problem["severity"] == "error" for problem in collisions)


def test_check_catalog_keeps_case_distinct_identifiers_apart_when_case_sensitive(
    tmp_path: Path,
) -> None:
    root = _make_repo(tmp_path, _case_collision_config(case_insensitive=False))
    _add_case_pair(root)

    _, problems = check_catalog(root, spec=load_spec(root))
    assert not [problem for problem in problems if problem["rule"] == "identifier.collision"]


# --------------------------------------------------------------------------- #
# metadata_extract delegates to classification handlers without DEFAULT_CONFIG
# --------------------------------------------------------------------------- #


def test_metadata_extract_module_has_no_default_config() -> None:
    import annex_library.metadata_extract as metadata_extract

    assert not hasattr(metadata_extract, "DEFAULT_CONFIG")


def test_extract_metadata_without_spec_uses_classification_bundle_hints() -> None:
    doi_result = extract_metadata(bundle_name="DOI-10.1002_smll.202311661", local_only=True)
    assert doi_result["collection"] == "DOI"
    assert doi_result["fields"]["doi"] == DOI

    isbn_result = extract_metadata(bundle_name=f"ISBN-{ISBN}", local_only=True)
    assert isbn_result["collection"] == "ISBN"
    assert isbn_result["fields"]["isbn"] == ISBN


def _classification_spec():
    return parse_spec(
        json.dumps(_config({"Papers": PRIMARY_COLLECTIONS["Papers"], "Books": PRIMARY_COLLECTIONS["Books"]})),
        source="test",
    )


def test_extract_metadata_uses_custom_named_doi_and_isbn_collections() -> None:
    spec = _classification_spec()

    paper = extract_metadata(
        bundle_name="DOI-10.1002_smll.202311661",
        metadata={
            "title": "Custom Paper",
            "authors": ["Ada Lovelace"],
            "source": "publisher",
            "url": f"https://doi.org/{DOI}",
            "published": "2026-01-01",
            "version_type": "journal-article",
        },
        local_only=True,
        spec=spec,
    )
    assert paper["collection"] == "Papers"
    assert paper["fields"]["doi"] == DOI
    assert paper["missing"] == []
    assert paper["ok"] is True

    book = extract_metadata(
        bundle_name=f"ISBN-{ISBN}",
        metadata={
            "title": "Custom Book",
            "authors": ["Grace Hopper"],
            "source": "publisher",
            "published": "2002",
        },
        local_only=True,
        spec=spec,
    )
    assert book["collection"] == "Books"
    assert book["fields"]["isbn"] == ISBN
    assert book["missing"] == []
    assert book["ok"] is True


def test_extract_metadata_delegates_explicit_custom_collection_bundle_hints() -> None:
    spec = _classification_spec()
    result = extract_metadata(
        collection="Papers",
        bundle_name="DOI-10.1002_smll.202311661",
        metadata={
            "title": "Custom Paper",
            "authors": ["Ada Lovelace"],
            "source": "publisher",
            "url": f"https://doi.org/{DOI}",
            "published": "2026-01-01",
            "version_type": "journal-article",
        },
        local_only=True,
        spec=spec,
    )
    assert result["collection"] == "Papers"
    assert result["fields"]["doi"] == DOI
    assert result["missing"] == []

    base = extract_metadata(
        collection="Notes",
        bundle_name="ISBN-978-0-306-40615-7",
        metadata={"title": "Not an ISBN record"},
        local_only=True,
        spec=parse_spec(
            json.dumps(_config({"Notes": PRIMARY_COLLECTIONS["Notes"]})), source="test"
        ),
    )
    assert base["collection"] == "Notes"
    assert "isbn" not in base["fields"]


def test_extract_metadata_enriches_custom_named_collections(monkeypatch) -> None:
    import annex_library.metadata_extract as metadata_extract

    spec = _classification_spec()
    crossref_calls: list[str] = []

    def fake_crossref(doi: str, *, timeout: float = 15.0):
        crossref_calls.append(doi)
        return {
            "doi": doi,
            "title": "Crossref Title",
            "authors": ["Ada Lovelace"],
            "published": "2025-01-01",
            "journal": "Nature",
            "url": f"https://doi.org/{doi}",
            "version_type": "journal-article",
            "source": "Crossref",
            "raw": {"DOI": doi},
        }

    monkeypatch.setattr(metadata_extract, "fetch_crossref", fake_crossref)
    paper = extract_metadata(
        collection="Papers",
        metadata={"doi": DOI, "title": "Caller Title"},
        local_only=False,
        spec=spec,
    )
    assert crossref_calls == [DOI]
    assert paper["collection"] == "Papers"
    assert paper["fields"]["title"] == "Caller Title"
    assert paper["fields"]["authors"] == ["Ada Lovelace"]
    assert paper["fields"]["url"] == f"https://doi.org/{DOI}"
    assert paper["fields"]["version_type"] == "journal-article"
    assert paper["missing"] == []
    assert paper["ok"] is True
    assert paper["sources"]["crossref"] == {"DOI": DOI}

    openlibrary_calls: list[str] = []

    def fake_openlibrary(isbn: str, *, timeout: float = 15.0):
        openlibrary_calls.append(isbn)
        return {
            "isbn": ISBN,
            "title": "OpenLibrary Title",
            "authors": ["Grace Hopper"],
            "publisher": "Academic Press",
            "published": "2002-11",
            "url": "https://openlibrary.org/isbn/9780306406157",
            "source": "OpenLibrary",
            "raw": {"key": f"ISBN:{ISBN}"},
        }

    monkeypatch.setattr(metadata_extract, "fetch_openlibrary", fake_openlibrary)
    book = extract_metadata(
        collection="Books",
        metadata={"isbn": ISBN, "title": "Caller Book"},
        local_only=False,
        spec=spec,
    )
    assert openlibrary_calls == [ISBN]
    assert book["collection"] == "Books"
    assert book["fields"]["title"] == "Caller Book"
    assert book["fields"]["authors"] == ["Grace Hopper"]
    assert book["fields"]["publisher"] == "Academic Press"
    assert book["missing"] == []
    assert book["ok"] is True
    assert book["sources"]["openlibrary"] == {"key": f"ISBN:{ISBN}"}
