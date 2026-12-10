"""Validation and watchdog acceptance on isolated Library repositories."""

import json
import time

from annex_library.index import Index
from annex_library.refresh import IndexManager
from annex_library.tools import annex_lib_check, annex_lib_search
from tests.fixtures import ISBN_META, _run, _write, _write_json, build_fixture


def test_check_isbn_collisions_bad_json_and_ignored_notes(tmp_path):
    root = build_fixture(tmp_path / "Library")
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), watch=False)

    valid_isbn = "978-0-08-087776-1"
    _write_json(root, f"ISBN/ISBN-{valid_isbn}/metadata.json", {**ISBN_META, "isbn": valid_isbn})
    _write(root, f"ISBN/ISBN-{valid_isbn}/summary.md", "# Valid Book\n")
    _run(root, "add", f"ISBN/ISBN-{valid_isbn}")
    assert annex_lib_check(manager, path=f"ISBN/ISBN-{valid_isbn}")["ok"]

    invalid = ("ISBN-978-0-12-227410-7-C5XKA6VZ", "ISBN-978-0-12-227410-7-YI73UQM9")
    for name in invalid:
        _write(root, f"ISBN/{name}/fixture.pdf", "Fixture")
    _run(root, "add", "ISBN")
    for name in invalid:
        result = annex_lib_check(manager, path=f"ISBN/{name}")
        assert {problem["rule"] for problem in result["diagnostics"]} == {"bundle.layout", "isbn.collision"}
        assert all("ISBN-978-0-12-227410-7" in p["repair"] for p in result["diagnostics"] if p["rule"] == "isbn.collision")

    try:
        manager.start()
        before = annex_lib_check(manager, path="DOI")
        search = annex_lib_search(manager, doi="10.1002/smll.202311661")["works"]
        bundle = "DOI/DOI-10.1002_smll.202311661"
        _write(root, f"{bundle}/one-notes.md", "---\ntags: [bad\n---\n")
        _write(root, f"{bundle}/two-notes.md", "# Reading notes\n")
        _run(root, "add", f"{bundle}/one-notes.md", f"{bundle}/two-notes.md")
        status = _run(root, "status", "--porcelain").stdout
        assert not manager.refresh_now()
        assert annex_lib_check(manager, path="DOI") == before
        assert annex_lib_search(manager, doi="10.1002/smll.202311661")["works"] == search
        assert _run(root, "status", "--porcelain").stdout == status

        broken_bundle = "DOI/DOI-10.1002_broken.2026"
        _write(root, f"{broken_bundle}/metadata.json", "{not valid json\n")
        _write(root, f"{broken_bundle}/summary.md", "")
        broken_diags = annex_lib_check(manager, path=broken_bundle)["diagnostics"]
        assert any(d["rule"] == "bundle.layout" and "JSON" in d["message"] for d in broken_diags)
    finally:
        manager.stop()


def test_watch_force_rebuild_equivalence_after_external_changes(tmp_path):
    upstream = build_fixture(tmp_path / "Upstream")
    root = tmp_path / "Library"
    _run(tmp_path, "clone", str(upstream), str(root))
    manager = IndexManager(Index(tmp_path / "index.sqlite3", root), poll_interval=0.1)
    manager.start()
    meta_rel = "Misc/20261121T125651.861607Z/metadata.json"
    original = json.loads((root / meta_rel).read_text(encoding="utf-8"))

    def expect(title, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = annex_lib_search(manager, title=title)
            if result["total_works"] == count:
                return result["works"]
            time.sleep(0.025)
        raise AssertionError((title, count, manager.state.last_error))

    def populate(rel_path, title):
        _write_json(root, rel_path, {**original, "title": title})

    try:
        populate(meta_rel, "FirstLocalTitle")
        expect("FirstLocalTitle", 1)
        populate(meta_rel, "SecondLocalTitle")
        expect("SecondLocalTitle", 1)
        _run(root, "restore", meta_rel)
        expect("SecondLocalTitle", 0)

        new_bundle = "Misc/20261121T125651.999999Z"
        _write_json(upstream, f"{new_bundle}/metadata.json", {**original, "id": "20261121T125651.999999Z", "title": "PulledTitle"})
        _write(upstream, f"{new_bundle}/summary.md", "# Pulled\n")
        _run(upstream, "add", new_bundle)
        _run(upstream, "commit", "-m", "Add catalog record upstream")
        _run(root, "pull", "--ff-only")
        assert expect("PulledTitle", 1)[0]["matched_version"] == "20261121T125651.999999Z"
        before = annex_lib_search(manager, collection="Misc")["works"]
        manager.refresh_now(force=True)
        assert annex_lib_search(manager, collection="Misc")["works"] == before
    finally:
        manager.stop()
