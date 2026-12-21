"""Write paths honour the checkout's config.json."""

import json
import re
import subprocess

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import (
    ToolError,
    annex_lib_check,
    annex_lib_edit,
    annex_lib_save,
    annex_lib_search,
)
from tests.fixtures import clone_fixture


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, encoding="utf-8").strip()


@pytest.fixture
def writer(fixture_library, tmp_path):
    root = clone_fixture(fixture_library, tmp_path / "Library")
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    yield manager
    manager.stop()


def paper(**updates):
    return dict(
        collection="DOI",
        doi="10.5555/acceptance",
        title="Acceptance paper",
        source="publisher",
        url="https://doi.org/10.5555/acceptance",
        published="2026-01-01",
        captured="2026-11-21",
        tags=["acceptance"],
        authors=["A. Example"],
        version_type="journal-article",
        body="# Acceptance paper\n",
        **updates,
    )


DOI_ONLY = {
    "schema": 2,
    "format": {
        "doi": r"^10\.\d{4,}/[^\s/]+(?:/[^\s/]+)*$",
        "stage": r"^library$",
        "published": "YYYY-MM-dd",
        "captured": "YYYY-MM-dd",
    },
    "collections": {
        "DOI": {
            "bundle": "DOI-{doi}",
            "entry_id": "DOI-{doi}",
            "classification": "doi",
            "kind": "paper",
            "case_insensitive": True,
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
        }
    },
}

DOI_REQUIRES_JOURNAL = {
    **DOI_ONLY,
    "collections": {
        "DOI": {
            **DOI_ONLY["collections"]["DOI"],
            "required": [*DOI_ONLY["collections"]["DOI"]["required"], "journal"],
        }
    },
}

PRODUCTS_ONLY = {
    "schema": 2,
    "format": {
        "vendor": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
        "id": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
        "stage": "^(draft|library|deprecated|archived)$",
        "category": "^(reagent|consumable|instrument|equipment|software|cloud|service|hardware|electronics|other)$",
        "captured": "YYYY-MM-dd",
        "verified": "YYYY-MM-dd",
        "quoted": "YYYY-MM-dd",
    },
    "collections": {
        "Products": {
            "bundle": "{vendor}/{id}",
            "entry_id": "P-{vendor}_{id}",
            "auto_id": {
                "template": "slug",
                "field": "id",
                "allow_explicit": True,
            },
            "assets_dir": "assets",
            "kind": "product",
            "required": [
                "vendor",
                "id",
                "title",
                "captured",
                "stage",
                "tags",
            ],
        }
    },
}


def write_config(root, payload):
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2) + "\n"
    (root / "config.json").write_text(text, encoding="utf-8")
    git(root, "add", "config.json")
    git(root, "commit", "-qm", "test: update config.json")


def assert_no_commit(root, before):
    assert git(root, "rev-parse", "HEAD") == before
    assert git(root, "status", "--porcelain", "--untracked-files=no") == ""


def test_save_rejects_disabled_collection(writer):
    root = writer.index.library_root
    write_config(root, DOI_ONLY)
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(
            writer,
            metadata={
                "collection": "ISBN",
                "isbn": "9780262033848",
                "title": "Introduction to Algorithms",
                "source": "publisher",
                "published": "2026-01-01",
                "captured": "2026-11-21",
                "tags": [],
                "authors": ["T. Cormen"],
                "body": "# CLRS\n",
            },
            request_id="isbn-disabled",
        )
    assert failure.value.code == "collection_disabled"
    assert "ISBN" in str(failure.value)
    assert "config.json" in str(failure.value)
    assert_no_commit(root, before)


def test_save_rejects_invalid_config(writer):
    root = writer.index.library_root
    write_config(root, "{not valid json\n")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="broken-config")
    assert failure.value.code == "invalid_config"
    assert "config.json" in str(failure.value)
    assert_no_commit(root, before)


def test_save_uses_default_spec_without_config(writer):
    root = writer.index.library_root
    (root / "config.json").unlink()
    git(root, "add", "-A")
    git(root, "commit", "-qm", "test: remove config.json")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="missing-config")
    assert failure.value.code == "invalid_config"
    assert "config.json" in str(failure.value)
    assert_no_commit(root, before)


def test_save_rejects_doi_when_format_is_narrowed(writer):
    root = writer.index.library_root
    narrowed = {
        **DOI_ONLY,
        "format": {**DOI_ONLY["format"], "doi": r"^10\.1017/[^\s/]+$"},
    }
    write_config(root, narrowed)
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="narrowed-only")
    assert failure.value.code == "validation_failed"
    assert "metadata.format.doi" in {
        problem["rule"] for problem in failure.value.detail["diagnostics"]
    }
    assert_no_commit(root, before)


def test_save_enforces_configured_required_field(writer):
    root = writer.index.library_root
    write_config(root, DOI_REQUIRES_JOURNAL)
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="needs-journal")
    assert failure.value.code == "validation_failed"
    assert "metadata.required.journal" in {
        problem["rule"] for problem in failure.value.detail["diagnostics"]
    }
    assert_no_commit(root, before)
    saved = annex_lib_save(writer, metadata=paper(journal="Nature"), request_id="with-journal")
    assert saved["status"] == "committed"


def test_edit_rejects_disabled_collection(writer):
    root = writer.index.library_root
    write_config(root, DOI_ONLY)
    writer.refresh_now()
    assert annex_lib_search(writer, collection="Misc")["total_works"] == 0
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_edit(
            writer,
            path="Misc/20261121T125651.861607Z",
            revision="0" * 40,
            field_updates={"tags": ["edited"]},
            request_id="edit-disabled",
        )
    assert failure.value.code == "collection_disabled"
    assert "config.json" in str(failure.value)
    assert_no_commit(root, before)

    with pytest.raises(ToolError) as unindexed:
        annex_lib_edit(
            writer,
            path="20261121T125651.861607Z",
            revision="0" * 40,
            field_updates={"tags": ["edited"]},
            request_id="edit-unindexed",
        )
    assert unindexed.value.code == "not_found"
    assert_no_commit(root, before)


def test_slug_auto_id_saves_chinese_title_in_products_collection(writer):
    root = writer.index.library_root
    write_config(root, PRODUCTS_ONLY)
    saved = annex_lib_save(
        writer,
        metadata={
            "collection": "Products",
            "vendor": "acme",
            "title": "葡萄糖脱氢酶",
            "captured": "2026-11-21",
            "stage": "library",
            "tags": ["enzyme"],
            "body": "# 葡萄糖脱氢酶\n",
        },
        request_id="products-cjk-slug",
    )
    assert saved["status"] == "committed"
    generated_id = saved["id"]
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", generated_id)
    assert generated_id.startswith("item-")
    assert saved["bundle"] == f"Products/acme/{generated_id}"
    assert saved["entry_id"] == f"P-acme_{generated_id}"
    metadata = json.loads((root / saved["metadata_path"]).read_text(encoding="utf-8"))
    assert metadata["id"] == generated_id

    checked = annex_lib_check(writer)
    assert checked["ok"] is True
    assert not [
        item for item in checked["diagnostics"] if item.get("severity") == "error"
    ]
