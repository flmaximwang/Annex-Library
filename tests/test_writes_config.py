"""Write paths honour the checkout's config.toml."""

import subprocess

import pytest

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import ToolError, annex_lib_edit, annex_lib_save, annex_lib_search
from tests.fixtures import clone_fixture


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def writer(fixture_library, tmp_path):
    root = clone_fixture(fixture_library, tmp_path / "Library")
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)
    manager.start()
    yield manager
    manager.stop()


def paper(**updates):
    return dict(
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


DOI_RULE = """\
[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\\.\\d{4,}_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
required = ["doi"]
"""

DOI_ONLY = """\
schema = 1

[collections.DOI]
required = ["title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"]

""" + DOI_RULE

DOI_REQUIRES_JOURNAL = DOI_ONLY.replace(
    '"version_type"]', '"version_type", "journal"]'
)


def write_config(root, text):
    (root / "config.toml").write_text(text)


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
    assert "config.toml" in str(failure.value)
    assert_no_commit(root, before)


def test_save_rejects_invalid_config(writer):
    root = writer.index.library_root
    write_config(root, "schema = 1\n[collections.DOI\n")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="broken-config")
    assert failure.value.code == "invalid_config"
    assert "config.toml" in str(failure.value)
    assert_no_commit(root, before)


def test_save_uses_default_spec_without_config(writer):
    root = writer.index.library_root
    saved = annex_lib_save(writer, metadata=paper(), request_id="default-spec")
    assert saved["status"] == "committed"
    assert saved["bundle"] == "DOI/DOI-10.5555_acceptance"
    assert git(root, "rev-parse", "HEAD") == saved["commit_sha"]


def test_save_rejects_doi_when_only_pmid_is_configured(writer):
    root = writer.index.library_root
    write_config(
        root,
        """\
schema = 1

[collections.DOI]
required = ["title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"]

[[collections.DOI.bundles]]
pattern = '^PMID-(?P<identifier>\\d+)$'
format = "pmid"
field = "pmid"
required = ["pmid"]
""",
    )
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="pmid-only")
    assert failure.value.code == "validation_failed"
    assert {problem["rule"] for problem in failure.value.detail["diagnostics"]} == {"doi.name"}
    assert_no_commit(root, before)


def test_save_enforces_configured_required_field(writer):
    root = writer.index.library_root
    write_config(root, DOI_REQUIRES_JOURNAL)
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_save(writer, metadata=paper(), request_id="needs-journal")
    assert failure.value.code == "validation_failed"
    assert "frontmatter.required.journal" in {
        problem["rule"] for problem in failure.value.detail["diagnostics"]
    }
    assert_no_commit(root, before)
    saved = annex_lib_save(writer, metadata=paper(journal="Nature"), request_id="with-journal")
    assert saved["status"] == "committed"


def test_edit_rejects_disabled_collection(writer):
    root = writer.index.library_root
    write_config(root, DOI_ONLY)
    work = annex_lib_search(writer, collection="Misc")["works"][0]
    version = work["versions"][0]
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(ToolError) as failure:
        annex_lib_edit(
            writer,
            path=version["record_path"],
            revision=version["revision"],
            field_updates={"tags": ["edited"]},
            request_id="edit-disabled",
        )
    assert failure.value.code == "collection_disabled"
    assert "config.toml" in str(failure.value)
    assert_no_commit(root, before)
