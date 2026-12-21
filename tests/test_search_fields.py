"""Schema 2 catalog scanning, SQLite field indexing, and custom collections.

These tests exercise :mod:`annex_library.catalog`, :mod:`annex_library.index`
and :mod:`annex_library.refresh` directly against disposable git checkouts so
they do not depend on the write/extract/validation modules.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from annex_library import cli
from annex_library.catalog import (
    Scanner,
    bundle_depth_for,
    catalog_scope,
    catalog_snapshot,
)
from annex_library.index import (
    Index,
    Query,
    normalize_field_key,
    normalize_field_value,
    search,
)
from annex_library.normalize import normalize_text
from annex_library.refresh import IndexManager
from annex_library.spec import SpecError, load_spec
from annex_library.tools import ToolError, annex_lib_search

DOCKER_BUNDLE = "Cheatsheet/docker"
POSTGRES_BUNDLE = "Cheatsheet/postgres"
BACKUP_BUNDLE = "Ops/backup"
PAPER_BUNDLE = "Papers/Paper-10.1002_smll.202311661"
PAPER_ENTRY_ID = "Paper-10.1002_smll.202311661"
PAPER_DOI = "10.1002/smll.202311661"

CONFIG: dict[str, Any] = {
    "schema": 2,
    "collections": {
        "Cheatsheet": {
            "bundle": "{id}",
            "entry_id": "{id}",
            "kind": "cheatsheet",
        },
        "Ops": {
            "bundle": "{service}",
            "entry_id": "{service}",
        },
        "Papers": {
            "bundle": "Paper-{doi}",
            "entry_id": "Paper-{doi}",
            "classification": "doi",
            "kind": "paper",
            "encode": {"doi": [["/", "_"]]},
        },
    },
}

DOCKER_META: dict[str, Any] = {
    "id": "docker",
    "title": "Docker Compose Cheatsheet",
    "source": "internal",
    "url": "https://internal.example/docker",
    "stage": "library",
    "captured": "2026-12-01",
    "tags": ["containers"],
    "type": "cheatsheet",
    "software": "Docker",
    "status": "active",
    "metadata_path": "spoofed/path",
    "docker-compose": "v1.2",
    "platforms": ["linux", "macos"],
    "pinned": True,
    "priority": 1,
    "sku": "GLDE-70-1192",
    "cas": "9001-37-0",
    "code": "A_B%50",
    "price": 120,
    "weight": "42.5",
    "sizes": [50, 150],
    "quoted": "2026-07-15",
    "label": "ＡＢＣ－１２３",
    "keywords": ["Alpha", "alpha", " ALPHA "],
    "mixed": ["ok", {"nested": "no"}, ["x"], None, ""],
    "meta": {"nested": "ignored"},
    "empty": "",
    "nothing": None,
    "empty_list": [],
    "empty_dict": {},
    "sources": {"wikipedia": {"url": "https://wikipedia.example/docker"}},
}

POSTGRES_META: dict[str, Any] = {
    "id": "postgres",
    "title": "PostgreSQL Cheatsheet",
    "source": "notes",
    "stage": "inbox",
    "captured": "2026-11-15",
    "tags": ["database"],
    "type": "cheatsheet",
    "software": "PostgreSQL",
    "status": "archived",
    "docker-compose": "v2.0",
    "platforms": ["linux"],
    "pinned": False,
    "priority": 2,
    "rating": 0,
    "code": "XYZ-1",
    "price": 90,
    "sizes": [40, 250],
    "quoted": "2026-01-10",
}

BACKUP_META: dict[str, Any] = {
    "service": "backup",
    "title": "Backup Service Runbook",
    "source": "runbook",
    "stage": "library",
    "captured": "2026-12-05",
    "tags": ["ops"],
    "type": "runbook",
    "software": "Backup",
    "status": "active",
    "platforms": ["linux"],
    "pinned": True,
    "priority": 1,
    "price": 600,
    "quoted": "2026-12-31",
}

PAPER_META: dict[str, Any] = {
    "doi": PAPER_DOI,
    "title": "Conductive Nanowires",
    "source": "Crossref",
    "stage": "library",
    "journal": "Small",
    "published": "2024-04-10",
    "captured": "2026-11-09",
    "tags": ["nanowire"],
    "type": "paper",
}


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "fixture")
    env.setdefault("GIT_AUTHOR_EMAIL", "fixture@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "fixture")
    env.setdefault("GIT_COMMITTER_EMAIL", "fixture@example.test")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc


def _write(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_json(root: Path, rel_path: str, payload: dict) -> Path:
    return _write(root, rel_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", ".")
    return root


def _commit(root: Path, message: str = "fixture") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)


def _add_bundle(root: Path, bundle: str, metadata: dict, *, summary: str = "# Summary\n") -> None:
    _write_json(root, f"{bundle}/metadata.json", metadata)
    _write(root, f"{bundle}/summary.md", summary)


@pytest.fixture()
def library(tmp_path: Path) -> Path:
    root = _init_repo(tmp_path / "Library")
    _write_json(root, "config.json", CONFIG)
    _write(root, "README.md", "# Custom Library\n")

    _add_bundle(
        root,
        DOCKER_BUNDLE,
        DOCKER_META,
        summary="# Docker\n\nBarley enzymes and 发酵大麦 notes.\n",
    )
    _write(root, f"{DOCKER_BUNDLE}/draft-notes.md", "# notes kept\n")

    _add_bundle(root, POSTGRES_BUNDLE, POSTGRES_META, summary="# PostgreSQL\n")
    _add_bundle(root, BACKUP_BUNDLE, BACKUP_META, summary="# Backup\n")
    _add_bundle(root, PAPER_BUNDLE, PAPER_META, summary="# Paper\n")
    _write(root, f"{PAPER_BUNDLE}/draft-notes.md", "# notes skipped\n")

    _commit(root, "fixture: custom collections")
    return root


@pytest.fixture()
def index(library: Path, tmp_path: Path) -> Index:
    idx = Index(tmp_path / "index.sqlite3", library)
    idx.build()
    yield idx
    idx.close()


def _works(index: Index, **kwargs: Any) -> list[str]:
    works, _ = search(index, Query(**kwargs))
    return [work.work_id for work in works]


def _entry_map(root: Path) -> dict[str, Any]:
    return {entry.entry_id: entry for entry in Scanner(root).scan().entries}


# --------------------------------------------------------------------------- #
# Spec-driven scope and scanning
# --------------------------------------------------------------------------- #


def test_catalog_scope_and_bundle_depth_require_a_spec(library: Path) -> None:
    assert catalog_scope(f"{DOCKER_BUNDLE}/metadata.json") is None
    assert bundle_depth_for("Cheatsheet") is None

    spec = load_spec(library)
    assert bundle_depth_for("Cheatsheet", spec) == 1
    assert bundle_depth_for("Unknown", spec) is None
    assert catalog_scope(f"{DOCKER_BUNDLE}/metadata.json", spec) == DOCKER_BUNDLE
    assert catalog_scope(f"{DOCKER_BUNDLE}/nested/deeper/file.md", spec) == DOCKER_BUNDLE
    assert catalog_scope("Cheatsheet", spec) is None
    assert catalog_scope("Unknown/x/metadata.json", spec) is None


def test_custom_collections_are_scanned_indexed_and_searched(library: Path, index: Index) -> None:
    by_id = _entry_map(library)
    assert set(by_id) == {"docker", "postgres", "backup", PAPER_ENTRY_ID}
    assert by_id["docker"].collection == "Cheatsheet"
    assert by_id["backup"].collection == "Ops"
    assert by_id[PAPER_ENTRY_ID].collection == "Papers"
    assert by_id[PAPER_ENTRY_ID].doi == PAPER_DOI

    assert set(_works(index, collection="Cheatsheet")) == {"docker", "postgres"}
    assert _works(index, collection="Ops") == ["backup"]
    assert _works(index, collection="Papers") == [PAPER_ENTRY_ID]

    # Custom collections are searchable through Query.fields as well.
    assert set(_works(index, collection="Cheatsheet", fields={"platforms": "macos"})) == {"docker"}
    assert _works(index, fields={"service": "backup"}) == ["backup"]
    assert _works(index, fields={"docker-compose": "v2.0"}) == ["postgres"]


def test_kind_is_nullable_when_omitted_and_populated_when_set(library: Path, index: Index) -> None:
    by_id = _entry_map(library)
    assert by_id["docker"].kind == "cheatsheet"
    assert by_id[PAPER_ENTRY_ID].kind == "paper"
    assert by_id["backup"].kind is None

    columns = {
        row["name"]: row for row in index.conn.execute("PRAGMA table_info(entries)").fetchall()
    }
    assert columns["kind"]["notnull"] == 0

    row = index.conn.execute(
        "SELECT kind FROM entries WHERE collection = 'Ops'"
    ).fetchone()
    assert row["kind"] is None

    # A NULL kind is not a "note" and must remain searchable.
    works, _ = search(index, Query(collection="Ops"))
    assert [work.work_id for work in works] == ["backup"]
    assert works[0].versions[0]["kind"] is None


def test_custom_metadata_fields_preserved_in_extra(library: Path) -> None:
    by_id = _entry_map(library)
    entry = by_id["docker"]
    extra = entry.extra
    assert extra["metadata_path"] == f"{DOCKER_BUNDLE}/metadata.json"
    assert extra["source"] == "internal"
    assert extra["url"] == "https://internal.example/docker"
    assert extra["stage"] == "library"
    assert extra["type"] == "cheatsheet"
    assert extra["docker-compose"] == "v1.2"
    assert extra["platforms"] == ["linux", "macos"]
    assert extra["pinned"] is True
    assert extra["priority"] == 1
    assert extra["label"] == "ＡＢＣ－１２３"
    assert extra["meta"] == {"nested": "ignored"}
    assert extra["mixed"] == ["ok", {"nested": "no"}, ["x"], None, ""]
    assert extra["sources"] == ["wikipedia"]
    assert extra["id"] == "docker"

    for excluded in ("title", "tags", "captured"):
        assert excluded not in extra
    for empty_key in ("empty", "nothing", "empty_list", "empty_dict"):
        assert empty_key not in extra

    # fields holds every top-level key except sources, including empty values.
    assert entry.fields["title"] == "Docker Compose Cheatsheet"
    assert entry.fields["pinned"] is True
    assert entry.fields["priority"] == 1
    assert entry.fields["empty"] == ""
    assert entry.fields["nothing"] is None
    assert "sources" not in entry.fields

    # Falsy scalars are preserved rather than dropped as empty.
    postgres_extra = by_id["postgres"].extra
    assert postgres_extra["pinned"] is False
    assert postgres_extra["rating"] == 0


def test_identifiers_include_the_configured_id_field(library: Path) -> None:
    by_id = _entry_map(library)
    assert by_id["backup"].identifiers == {"service": "backup"}
    assert by_id["docker"].identifiers == {"id": "docker"}
    assert by_id[PAPER_ENTRY_ID].identifiers == {"doi": PAPER_DOI}


# --------------------------------------------------------------------------- #
# Field matching semantics
# --------------------------------------------------------------------------- #


def test_field_normalization_preserves_punctuation_casefold_and_nfkc() -> None:
    assert normalize_field_key(" Docker-Compose ") == "docker-compose"
    assert normalize_field_value("V1.2") == "v1.2"
    assert normalize_field_value("Docker-Compose") == "docker-compose"
    assert normalize_field_value("10.1002/SMLL.202311661") == "10.1002/smll.202311661"
    assert normalize_field_value("ＡＢＣ－１２３") == "abc-123"
    assert normalize_field_value(True) == "true"
    assert normalize_field_value(False) == "false"
    assert normalize_field_value(1) == "1"
    # Unlike normalize_text, punctuation is never collapsed to spaces.
    assert normalize_field_value("docker-compose v1.2") != normalize_text("docker-compose v1.2")
    assert normalize_field_value("docker-compose v1.2") == "docker-compose v1.2"


def test_exact_field_matching_keeps_dots_slashes_and_nfkc(index: Index) -> None:
    assert _works(index, fields={"DOCKER-COMPOSE": "V1.2"}) == ["docker"]
    assert _works(index, fields={"ｄｏｃｋｅｒ-ｃｏｍｐｏｓｅ": "ｖ１.２"}) == ["docker"]
    # Punctuation is significant: "v1 2" must not match "v1.2".
    assert _works(index, fields={"docker-compose": "v1 2"}) == []
    assert _works(index, fields={"DOI": "10.1002/SMLL.202311661"}) == [PAPER_ENTRY_ID]
    assert _works(index, fields={"label": "abc-123"}) == ["docker"]


def test_list_bool_int_matching_and_nested_containers_skipped(
    library: Path, index: Index
) -> None:
    assert set(_works(index, fields={"platforms": "linux"})) == {
        "backup",
        "docker",
        "postgres",
    }
    assert _works(index, fields={"platforms": "macos"}) == ["docker"]
    assert _works(index, fields={"platforms": "windows"}) == []

    assert set(_works(index, fields={"pinned": "true"})) == {"backup", "docker"}
    assert _works(index, fields={"pinned": "false"}) == ["postgres"]
    assert set(_works(index, fields={"priority": "1"})) == {"backup", "docker"}
    assert _works(index, fields={"priority": "2"}) == ["postgres"]
    assert _works(index, fields={"rating": "0"}) == ["postgres"]

    # Nested dicts (including sources and arbitrary custom dicts) are not indexed.
    assert _works(index, fields={"meta": "ignored"}) == []
    assert _works(index, fields={"sources": "wikipedia"}) == []
    assert _works(index, fields={"empty": ""}) == []
    assert _works(index, fields={"nothing": "none"}) == []

    # Only scalar list elements are indexed: dict/list/None items are skipped.
    assert _works(index, fields={"mixed": "ok"}) == ["docker"]
    assert _works(index, fields={"mixed": "nested"}) == []
    assert _works(index, fields={"mixed": "x"}) == []

    mixed_rows = [
        row["value_norm"]
        for row in index.conn.execute(
            "SELECT f.value_norm FROM entry_fields f JOIN entries e ON e.id = f.entry_id "
            "WHERE e.entry_id = 'docker' AND f.field_key = 'mixed' ORDER BY f.value_norm"
        ).fetchall()
    ]
    assert mixed_rows == ["ok"]

    # Duplicate list entries normalizing to the same value are stored once.
    keyword_rows = [
        row["value_norm"]
        for row in index.conn.execute(
            "SELECT f.value_norm FROM entry_fields f JOIN entries e ON e.id = f.entry_id "
            "WHERE e.entry_id = 'docker' AND f.field_key = 'keywords'"
        ).fetchall()
    ]
    assert keyword_rows == ["alpha"]

    skipped = index.conn.execute(
        "SELECT count(*) FROM entry_fields f JOIN entries e ON e.id = f.entry_id "
        "WHERE e.entry_id = 'docker' AND f.field_key IN "
        "('meta', 'sources', 'empty', 'nothing', 'empty_list', 'empty_dict')"
    ).fetchone()[0]
    assert skipped == 0


def test_multi_field_and_semantics_and_builtin_fields(index: Index) -> None:
    assert _works(
        index,
        fields={"type": "cheatsheet", "platforms": "macos", "pinned": "true"},
    ) == ["docker"]
    assert _works(
        index,
        fields={"type": "cheatsheet", "platforms": "macos", "docker-compose": "v2.0"},
    ) == []

    # Built-in metadata keys (source, stage, type) are indexed as fields too.
    assert _works(index, fields={"source": "internal"}) == ["docker"]
    assert _works(index, fields={"stage": "inbox"}) == ["postgres"]
    assert _works(index, fields={"stage": "library", "source": "runbook"}) == ["backup"]
    assert _works(
        index,
        collection="Ops",
        fields={"type": "runbook", "pinned": "true"},
    ) == ["backup"]
    assert _works(index, collection="Cheatsheet", fields={"source": "runbook"}) == []


def test_summary_body_and_numeric_values_are_indexed(library: Path, index: Index) -> None:
    docker = _entry_map(library)["docker"]
    assert "Barley enzymes and 发酵大麦 notes." in docker.body
    assert "barley" in docker.body_norm
    assert "发酵大麦" in docker.body_norm

    rows = {
        row["field_key"]: row["value_num"]
        for row in index.conn.execute(
            "SELECT f.field_key, f.value_num FROM entry_fields f "
            "JOIN entries e ON e.id = f.entry_id WHERE e.entry_id = 'docker'"
        ).fetchall()
    }
    assert rows["price"] == 120.0
    assert rows["weight"] == 42.5
    assert rows["priority"] == 1.0
    assert rows["sku"] is None
    assert rows["code"] is None
    # Booleans and nonnumeric strings are not indexed as numbers.
    assert rows["pinned"] is None


def test_text_search_matches_summary_body_only_words(index: Index) -> None:
    results, _ = search(index, Query(text="barley"))
    assert [work.work_id for work in results] == ["docker"]

    results, _ = search(index, Query(text="发酵大麦"))
    assert [work.work_id for work in results] == ["docker"]


def test_text_search_matches_custom_field_values(index: Index) -> None:
    results, _ = search(index, Query(text="9001-37-0"))
    assert [work.work_id for work in results] == ["docker"]

    results, _ = search(index, Query(text="GLDE-70-1192"))
    assert [work.work_id for work in results] == ["docker"]


def test_fields_contains_operator_is_case_insensitive_and_wildcard_literal(
    index: Index,
) -> None:
    assert _works(index, fields={"sku": {"contains": "70-119"}}) == ["docker"]
    assert _works(index, fields={"sku": {"contains": "glde-70"}}) == ["docker"]
    assert _works(index, fields={"cas": {"contains": "9001"}}) == ["docker"]
    assert _works(index, fields={"cas": {"contains": "NOPE"}}) == []

    # LIKE wildcards in the operand are literal, not metacharacters.
    assert _works(index, fields={"code": {"contains": "%"}}) == ["docker"]
    assert _works(index, fields={"code": {"contains": "_"}}) == ["docker"]
    assert _works(index, fields={"code": {"contains": "a_b%5"}}) == ["docker"]


def test_fields_operators_are_anded_on_the_same_field_row(index: Index) -> None:
    assert _works(
        index,
        fields={"sku": {"eq": "glde-70-1192", "contains": "70-119"}},
    ) == ["docker"]
    assert _works(
        index,
        fields={"sku": {"eq": "glde-70-1192", "contains": "missing"}},
    ) == []

    # No single list element in postgres satisfies both bounds.
    assert _works(index, fields={"sizes": {"gte": 100, "lte": 200}}) == ["docker"]


def test_fields_numeric_range_operators_compare_numerically(index: Index) -> None:
    assert set(_works(index, fields={"price": {"gte": 100, "lte": 500}})) == {"docker"}
    assert set(_works(index, fields={"price": {"gt": 100}})) == {"backup", "docker"}
    assert _works(index, fields={"price": {"lt": 100}}) == ["postgres"]
    assert set(_works(index, fields={"price": {"lte": 120}})) == {"docker", "postgres"}
    # 90 is numerically below 100 even though "90" sorts above "100" as text.
    assert set(_works(index, fields={"price": {"gte": 100}})) == {"backup", "docker"}


def test_fields_iso_date_range_operators_compare_normalized_strings(index: Index) -> None:
    assert set(
        _works(
            index,
            fields={"quoted": {"gte": "2026-06-01", "lte": "2026-12-31"}},
        )
    ) == {"backup", "docker"}
    assert _works(index, fields={"quoted": {"lt": "2026-07-15"}}) == ["postgres"]
    assert set(_works(index, fields={"quoted": {"lte": "2026-07-15"}})) == {
        "docker",
        "postgres",
    }


def test_summary_filters_echo_query_fields(index: Index) -> None:
    _, summary = search(index, Query(fields={"type": "runbook"}))
    assert summary["filters"]["fields"] == {"type": "runbook"}

    _, summary = search(index, Query(text="Docker"))
    assert summary["filters"]["fields"] == {}


def test_doi_first_ordering_on_custom_doi_classified_collection(index: Index) -> None:
    works, _ = search(index, Query(collection="Papers,Cheatsheet"))
    order = [work.work_id for work in works]
    # The Papers entry (non-empty doi, custom collection name) sorts before the
    # newer non-DOI Cheatsheet entries even though no collection is named "DOI".
    assert order == [PAPER_ENTRY_ID, "docker", "postgres"]
    assert works[0].versions[0]["collection"] == "Papers"


def test_doi_classification_skips_notes_while_base_collection_keeps_them(
    library: Path,
) -> None:
    spec = load_spec(library)

    paper_notes = f"{PAPER_BUNDLE}/draft-notes.md"
    docker_notes = f"{DOCKER_BUNDLE}/draft-notes.md"
    assert catalog_scope(paper_notes, spec) is None
    assert catalog_scope(docker_notes, spec) == DOCKER_BUNDLE

    files, _ = catalog_snapshot(library, spec=spec)
    assert paper_notes not in files
    assert docker_notes in files

    scan = Scanner(library, spec=spec).scan()
    by_id = {entry.entry_id: entry for entry in scan.entries}
    assert paper_notes not in {a.path for a in by_id[PAPER_ENTRY_ID].attachments}
    assert docker_notes in {a.path for a in by_id["docker"].attachments}
    assert not any("draft-notes" in d["path"] for d in scan.diagnostics if d["path"] == paper_notes)


# --------------------------------------------------------------------------- #
# Refresh and missing config
# --------------------------------------------------------------------------- #


def test_incremental_refresh_tracks_custom_collection_addition_and_update(
    library: Path, tmp_path: Path
) -> None:
    manager = IndexManager(Index(tmp_path / "refresh.sqlite3", library), watch=False)
    try:
        manager.start()
        assert set(_works(manager.index, collection="Cheatsheet")) == {"docker", "postgres"}

        # Add an uncommitted bundle so the Git revision does not change; only
        # spec-aware scope detection can pick it up for an incremental refresh.
        _add_bundle(
            library,
            "Cheatsheet/redis",
            {
                "id": "redis",
                "title": "Redis Cheatsheet",
                "source": "notes",
                "stage": "library",
                "captured": "2026-12-10",
                "docker-compose": "v3.0",
                "pinned": True,
            },
            summary="# Redis\n",
        )
        assert manager.refresh_now() is True
        assert set(_works(manager.index, collection="Cheatsheet")) == {
            "docker",
            "postgres",
            "redis",
        }
        assert _works(manager.index, fields={"docker-compose": "v3.0"}) == ["redis"]

        # Update an existing bundle's metadata.json in place (also uncommitted).
        meta_file = library / DOCKER_BUNDLE / "metadata.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        meta["title"] = "Docker Compose Updated Cheatsheet"
        meta["docker-compose"] = "v9.9"
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

        assert manager.refresh_now() is True
        assert _works(manager.index, fields={"docker-compose": "v1.2"}) == []
        assert _works(manager.index, fields={"docker-compose": "v9.9"}) == ["docker"]
        results, _ = search(manager.index, Query(text="updated cheatsheet"))
        assert [work.work_id for work in results] == ["docker"]
    finally:
        manager.stop()


def test_missing_config_raises_spec_error_everywhere(tmp_path: Path) -> None:
    root = _init_repo(tmp_path / "NoConfig")
    _write(root, "README.md", "# No config\n")
    _add_bundle(root, "Cheatsheet/docker", {"id": "docker", "title": "Docker"})
    _commit(root, "fixture: no config")

    with pytest.raises(SpecError):
        catalog_snapshot(root)
    with pytest.raises(SpecError):
        Scanner(root).scan()

    manager = IndexManager(Index(tmp_path / "missing.sqlite3", root), watch=False)
    try:
        with pytest.raises(SpecError):
            manager.refresh_now()
        assert manager.is_stale() is True
    finally:
        manager.stop()


# --------------------------------------------------------------------------- #
# End-to-end field filters through the public tool, CLI ``--field``/``--fields``
# --------------------------------------------------------------------------- #


@pytest.fixture()
def search_manager(library: Path, tmp_path: Path):
    manager = IndexManager(Index(tmp_path / "tool-fields.sqlite3", library), watch=False)
    manager.start()
    try:
        yield manager
    finally:
        manager.stop()


def _work_ids(payload: dict) -> list[str]:
    return [work["work_id"] for work in payload["works"]]


def test_annex_lib_search_fields_matches_exactly_and_case_insensitively(
    search_manager,
) -> None:
    payload = annex_lib_search(search_manager, fields={"software": "DOCKER"})
    assert _work_ids(payload) == ["docker"]
    assert payload["total_works"] == 1
    assert payload["query"]["fields"] == {"software": "DOCKER"}

    punctuation = annex_lib_search(search_manager, fields={"docker-compose": "V1.2"})
    assert _work_ids(punctuation) == ["docker"]
    assert annex_lib_search(search_manager, fields={"docker-compose": "v1 2"})[
        "total_works"
    ] == 0

    bool_and_number = annex_lib_search(search_manager, fields={"pinned": True, "priority": 1})
    assert set(_work_ids(bool_and_number)) == {"docker", "backup"}


def test_annex_lib_search_fields_matches_scalar_list_elements(search_manager) -> None:
    payload = annex_lib_search(search_manager, fields={"platforms": "MACOS"})
    assert _work_ids(payload) == ["docker"]

    linux = annex_lib_search(search_manager, fields={"platforms": "linux"})
    assert set(_work_ids(linux)) == {"docker", "postgres", "backup"}


def test_annex_lib_search_fields_combines_multiple_fields_with_and(search_manager) -> None:
    both = annex_lib_search(
        search_manager, fields={"software": "docker", "status": "active"}
    )
    assert _work_ids(both) == ["docker"]
    assert both["query"]["fields"] == {"software": "docker", "status": "active"}

    mismatch = annex_lib_search(
        search_manager, fields={"software": "docker", "status": "archived"}
    )
    assert mismatch["total_works"] == 0
    assert _work_ids(mismatch) == []


def test_annex_lib_search_fields_substring_and_range_operators(search_manager) -> None:
    substring = annex_lib_search(
        search_manager, fields={"sku": {"contains": "70-119"}}
    )
    assert _work_ids(substring) == ["docker"]
    assert substring["query"]["fields"] == {"sku": {"contains": "70-119"}}

    price_range = annex_lib_search(
        search_manager, fields={"price": {"gte": 100, "lte": 500}}
    )
    assert _work_ids(price_range) == ["docker"]

    date_range = annex_lib_search(
        search_manager,
        fields={"quoted": {"gte": "2026-06-01", "lte": "2026-12-31"}},
    )
    assert set(_work_ids(date_range)) == {"backup", "docker"}

    text_field = annex_lib_search(search_manager, text="GLDE-70-1192")
    assert _work_ids(text_field) == ["docker"]


@pytest.mark.parametrize(
    "fields",
    [
        ["software=docker"],
        "software=docker",
        {"": "docker"},
        {"   ": "docker"},
        {1: "docker"},
        {"software": "   "},
        {"software": ["docker"]},
        {"software": {"nested": "no"}},
        {"software": None},
        {"software": {}},
        {"software": {"eq": "docker", "unknown": "x"}},
        {"software": {"unknown": "docker"}},
        {"priority": {"gt": True}},
        {"priority": {"gte": float("inf")}},
        {"priority": {"lt": float("nan")}},
        {"priority": {"gt": None}},
        {"priority": {"gt": ["1"]}},
        {"sku": {"contains": ""}},
        {"sku": {"contains": "   "}},
        {"sku": {"contains": ["x"]}},
        {"sku": {"eq": ""}},
    ],
)
def test_annex_lib_search_rejects_invalid_fields(search_manager, fields: object) -> None:
    with pytest.raises(ToolError) as failure:
        annex_lib_search(search_manager, fields=fields)
    assert failure.value.code == "invalid_argument"


def test_cli_search_accepts_repeated_field_filters(library: Path, tmp_path: Path, capsys) -> None:
    code = cli.main(
        [
            "search",
            "--library",
            str(library),
            "--index",
            str(tmp_path / "cli-field-filters.sqlite3"),
            "--field",
            "software=docker",
            "--field",
            "status=active",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert _work_ids(payload) == ["docker"]
    assert payload["query"]["fields"] == {
        "software": "docker",
        "status": "active",
    }


def test_cli_search_accepts_fields_json_object(library: Path, tmp_path: Path, capsys) -> None:
    code = cli.main(
        [
            "search",
            "--library",
            str(library),
            "--index",
            str(tmp_path / "cli-fields-json.sqlite3"),
            "--fields",
            '{"software": "docker"}',
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert _work_ids(payload) == ["docker"]
    assert payload["query"]["fields"] == {"software": "docker"}


def test_cli_search_accepts_fields_operator_objects(library: Path, tmp_path: Path, capsys) -> None:
    code = cli.main(
        [
            "search",
            "--library",
            str(library),
            "--index",
            str(tmp_path / "cli-fields-operators.sqlite3"),
            "--fields",
            '{"price": {"gte": 100, "lte": 500}}',
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert _work_ids(payload) == ["docker"]
    assert payload["query"]["fields"] == {"price": {"gte": 100, "lte": 500}}


@pytest.mark.parametrize("bad_field", ["missing-equals", "=docker", "   =docker"])
def test_cli_search_rejects_malformed_field_with_usage_error(
    library: Path, tmp_path: Path, capsys, bad_field: str
) -> None:
    code = cli.main(
        [
            "search",
            "--library",
            str(library),
            "--index",
            str(tmp_path / "cli-field-malformed.sqlite3"),
            "--field",
            bad_field,
        ]
    )
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "usage"
    assert "--field" in payload["error"]["message"]
