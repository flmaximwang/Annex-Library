"""Disposable Library checkout fixtures for the Annex Library test suite.

Each fixture is a real ``git`` + ``git-annex`` repository built from scratch so
that catalog rules, annex placeholder handling and index rebuilds are exercised
against actual Git/annex behaviour instead of mocks.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

GIT_ANEX_ATTRS = """\
* annex.largefiles=nothing
*.pdf annex.largefiles=anything
*.png annex.largefiles=anything
"""


def is_windows_symlink_privilege_error(exc: BaseException) -> bool:
    """True only when Windows denied a symlink for lack of privilege."""
    if sys.platform != "win32" or not isinstance(exc, OSError):
        return False
    return getattr(exc, "winerror", None) == 1314 or exc.errno in (
        errno.EPERM,
        errno.EACCES,
    )


WILEY_META = {
    "doi": "10.1002/smll.202311661",
    "title": "Fabrication of Electronically Conductive Protein-Heme Nanowires for Power Harvesting",
    "authors": [
        "Lorenzo Travaglini",
        "Nga T. Lam",
        "Artur Sawicki",
        "Hee-Jeong Cha",
        "Dominic J. Glover",
    ],
    "source": "Crossref / publisher (Wiley)",
    "url": "https://doi.org/10.1002/smll.202311661",
    "journal": "Small",
    "published": "2024-04-10",
    "captured": "2026-11-09",
    "stage": "library",
    "work_id": "travaglini-conductive-heme-nanowires",
    "version_type": "journal-article",
    "tags": ["gamma-prefoldin", "protein-heme", "nanowire", "conductive-AFM", "bioelectronics"],
}

WILEY_SUMMARY = """\
# Fabrication of Electronically Conductive Protein-Heme Nanowires for Power Harvesting

## One-liner

Heme arranged along gamma-prefoldin filaments conducts and harvests power from humidity.
"""

ARXIV_META = {
    "doi": "10.48550/arXiv.2310.10042",
    "title": "Conductive protein-heme nanowires from gamma-prefoldin",
    "authors": ["Lorenzo Travaglini", "Artur Sawicki", "Dominic J. Glover"],
    "source": "arXiv",
    "url": "https://doi.org/10.48550/arXiv.2310.10042",
    "journal": "arXiv preprint",
    "published": "2023-10-15",
    "captured": "2026-11-09",
    "stage": "library",
    "work_id": "travaglini-conductive-heme-nanowires",
    "version_type": "preprint",
    "tags": ["gamma-prefoldin", "protein-heme", "nanowire", "preprint"],
}

ARXIV_SUMMARY = """\
# Conductive protein-heme nanowires from gamma-prefoldin

Preprint of the Small paper.
"""

ARXIV_NOTES_MALFORMED = """\
---
source: arxiv
tags: [gamma-prefoldin, nanowire
captured: 2026-11-09
---

Notes with malformed YAML: this must stay outside the catalog.
"""

MISC_SUMMARY = """\
# 邻近标记能为虚拟细胞提供什么数据集
"""

BILIBILI_META = {
    "video_id": "BV1YZ4b6gEjv",
    "title": "连续两天超 2 万亿！这波反弹还能走多久？",
    "authors": ["长赢之道研究院"],
    "source": "长赢之道研究院（B站，mid 388067280）",
    "url": "https://www.bilibili.com/video/BV1YZ4b6gEjv",
    "published": "2026-11-05T18:25+08:00",
    "captured": "2026-11-07",
    "stage": "library",
    "tags": ["A股", "上证指数", "视频摘要"],
}

BILIBILI_SUMMARY = """\
# 长赢之道研究院｜《连续两天超 2 万亿！这波反弹还能走多久？》
"""

YOUTUBE_META = {
    "video_id": "abc123",
    "title": "Conductive AFM Webinar",
    "authors": ["Park Systems"],
    "source": "Park Systems (YouTube)",
    "url": "https://www.youtube.com/watch?v=abc123",
    "published": "2022-05-12T00:00:00Z",
    "captured": "2026-11-07",
    "stage": "library",
    "tags": ["afm", "webinar"],
}

YOUTUBE_SUMMARY = """\
# Park Systems | Conductive AFM Webinar
"""

ISBN_META = {
    "isbn": "978-0-306-40615-7",
    "title": "Quantum Chemistry",
    "authors": ["Ira N. Levine"],
    "source": "publisher",
    "published": "2010",
    "captured": "2026-11-25",
    "stage": "library",
    "tags": ["chemistry", "quantum-chemistry"],
    "publisher": "Springer",
    "edition": "5th",
    "language": "en",
}

ISBN_SUMMARY = """\
# Quantum Chemistry

A distillation of the archived PDF.
"""


def _run(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "fixture")
    env.setdefault("GIT_AUTHOR_EMAIL", "fixture@example.test")
    env.setdefault("GIT_COMMITTER_NAME", "fixture")
    env.setdefault("GIT_COMMITTER_EMAIL", "fixture@example.test")
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", env=env)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}")
    return proc


def _write(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_json(root: Path, rel_path: str, payload: dict) -> Path:
    return _write(root, rel_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _write_bytes(root: Path, rel_path: str, data: bytes) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _pdf_bytes(marker: str) -> bytes:
    return b"%PDF-1.4\n% fixture " + marker.encode() + b"\n% dummy payload\nendobj\n"


def build_fixture(root: Path, *, with_annex: bool = True) -> Path:
    """Create a disposable Library checkout with clean v0.4.0 catalog bundles."""
    root.mkdir(parents=True, exist_ok=True)
    _run(root, "init", "-q", ".")
    _write(root, ".gitattributes", GIT_ANEX_ATTRS)
    _write(root, "README.md", "# Fixture Library\n\nDisposable checkout for tests.\n")
    _write(
        root,
        "config.json",
        (Path(__file__).resolve().parents[1] / "config.example.json").read_text(
            encoding="utf-8"
        ),
    )

    # --- DOI: flat two-level bundles (DOI/DOI-<encoded>/{metadata.json,summary.md})
    wiley_bundle = "DOI/DOI-10.1002_smll.202311661"
    _write_json(root, f"{wiley_bundle}/metadata.json", WILEY_META)
    _write(root, f"{wiley_bundle}/summary.md", WILEY_SUMMARY)
    wiley_pdf = (
        f"{wiley_bundle}/Small - 2024 - Travaglini - Fabrication of Electronically Conductive "
        "Protein%E2%80%90Heme Nanowires.pdf"
    )
    _write_bytes(root, wiley_pdf, _pdf_bytes("wiley"))
    asset_png = f"{wiley_bundle}/assets/fig3a_nyquist.png"
    _write_bytes(root, asset_png, b"\x89PNG\r\n\x1a\nfixture")

    arxiv_bundle = "DOI/DOI-10.48550_arXiv.2310.10042"
    _write_json(root, f"{arxiv_bundle}/metadata.json", ARXIV_META)
    _write(root, f"{arxiv_bundle}/summary.md", ARXIV_SUMMARY)
    _write(root, f"{arxiv_bundle}/arxiv-notes.md", ARXIV_NOTES_MALFORMED)
    arxiv_pdf = f"{arxiv_bundle}/travaglini-2023-arxiv-2310.10042.pdf"
    _write_bytes(root, arxiv_pdf, _pdf_bytes("arxiv"))

    # --- DOI: bundle with only notes (outside the catalog)
    _write(
        root,
        "DOI/DOI-10.1126_science.aah6219/SCIENCE-Notes-Only/pdf-notes.md",
        "---\ntype: paper-note\nsource: pubmed\n---\n\n# Notes only bundle\n",
    )

    # --- Misc: two bundles, adjacent captured dates to prove inclusive ranges
    _write_json(
        root,
        "Misc/20261121T125651.861607Z/metadata.json",
        {
            "id": "20261121T125651.861607Z",
            "title": "邻近标记能为虚拟细胞提供什么数据集",
            "source": "internal-synthesis",
            "url": "multiple - see references",
            "published": "2026-11-11",
            "captured": "2026-11-11",
            "stage": "library",
            "tags": ["proximity-labeling", "virtual-cell", "dataset-design"],
            "legacy_path": "Topics/2026-11-11_proximity-labeling.md",
        },
    )
    _write(root, "Misc/20261121T125651.861607Z/summary.md", MISC_SUMMARY)

    _write_json(
        root,
        "Misc/20261121T125651.861611Z/metadata.json",
        {
            "id": "20261121T125651.861611Z",
            "title": "模型选型备忘",
            "source": "internal-synthesis",
            "url": "multiple - see references",
            "published": "2026-11-11",
            "captured": "2026-11-14",
            "stage": "library",
            "tags": ["llm", "model-selection", "pricing"],
        },
    )
    _write(root, "Misc/20261121T125651.861611Z/summary.md", "# 模型选型备忘\n")

    # --- Videos
    bili_bundle = "Bilibili/BV1YZ4b6gEjv/长赢之道研究院_2026-11-05_连续两天超2万亿"
    _write_json(root, f"{bili_bundle}/metadata.json", BILIBILI_META)
    _write(root, f"{bili_bundle}/summary.md", BILIBILI_SUMMARY)
    _write_bytes(root, f"{bili_bundle}/assets/frame01.png", b"\x89PNG\r\n\x1a\nfixture")

    yt_bundle = "YouTube/abc123/Park Systems_2022-05-12_Conductive-AFM-Webinar"
    _write_json(root, f"{yt_bundle}/metadata.json", YOUTUBE_META)
    _write(root, f"{yt_bundle}/summary.md", YOUTUBE_SUMMARY)

    # --- ISBN: book bundle plus chapter distillation docs that are attachments
    isbn_bundle = "ISBN/ISBN-978-0-306-40615-7"
    _write_json(root, f"{isbn_bundle}/metadata.json", ISBN_META)
    _write(root, f"{isbn_bundle}/summary.md", ISBN_SUMMARY)
    _write_bytes(
        root,
        f"{isbn_bundle}/Levine. (2010). Quantum Chemistry. 5th ed..pdf",
        _pdf_bytes("isbn-book"),
    )
    _write(root, f"{isbn_bundle}/ch01/verified.md", "# chapter distillation\n")
    _write(root, f"{isbn_bundle}/ch01/skills/skill-x/SKILL.md", "# skill\n")

    _run(root, "annex", "init", "-q", check=False) if with_annex else None
    (
        _run(root, "add", ".gitattributes", "README.md", "config.json")
        if with_annex
        else _run(root, "add", "-A")
    )
    _run(root, "commit", "-qm", "fixture: initial library")

    if with_annex:
        _run(root, "annex", "add", wiley_pdf, arxiv_pdf, asset_png)
        _write(root, "README.md", "# Fixture Library\n\nDisposable checkout for tests.\n")
        _run(root, "add", "-A")
        _run(root, "commit", "-qm", "fixture: remaining catalog files")
    else:
        _run(root, "add", "-A")
        _run(root, "commit", "-qm", "fixture: remaining catalog files")
    return root


def drop_annex_content(root: Path, rel_path: str) -> None:
    """Turn a present annex file into a placeholder (dangling by design)."""
    proc = subprocess.run(
        ["git", "annex", "drop", "--force", rel_path],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git annex drop failed: {proc.stderr}")
    _run(root, "commit", "-qm", f"fixture: drop {rel_path}", check=False)


def clone_fixture(source: Path, target: Path) -> Path:
    """Copy a fixture checkout (including .git) for a destructive test."""
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, symlinks=True)
    # git-annex caches the inode of ``.git/annex/sentinal`` in
    # ``sentinal.cache`` to detect repositories that moved or were copied.
    # On Windows a recreated sentinel makes the clean filter annex files
    # that ``annex.largefiles=nothing`` excludes. Hard-linking the sentinel
    # keeps its identity stable across fixture clones.
    sentinel = source / ".git" / "annex" / "sentinal"
    cloned = target / ".git" / "annex" / "sentinal"
    if sentinel.exists() and cloned.exists():
        try:
            cloned.unlink()
            os.link(sentinel, cloned)
        except OSError:
            if not cloned.exists():
                shutil.copy2(sentinel, cloned)
    return target
