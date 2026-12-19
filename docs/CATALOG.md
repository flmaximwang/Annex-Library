# Catalog Specification (`metadata.json` + `summary.md`)

Every catalog record lives inside a bundle directory under one of the seven collections (`DOI`, `ISBN`, `Misc`, `SelfHosted`, `Bilibili`, `YouTube`, `Vimeo`), configured via [`config.json`](CATALOG-CONFIG.md).

## 1. Universal bundle contract

1. **One bundle = one `metadata.json` + one `summary.md`:**
   - `metadata.json` is the single source of truth for structured catalog metadata. Its top-level holds normalized catalog fields; optional `"sources"` stores raw upstream payloads (`crossref`, `openlibrary`, `pdf`, `legacy_frontmatter`, etc.) without affecting schema validation.
   - `summary.md` sits directly inside the bundle directory and contains **pure Markdown** (no YAML frontmatter). `annex-lib save` allows omitting `body` and creates an empty `summary.md`.
   - `annex-lib check` requires **both** `metadata.json` and `summary.md` in every bundle of an enabled collection (missing either is an `error`).
2. **Short `entry_id`:**
   - Every entry carries a collection-scoped short `entry_id` rendered from `collections.<Name>.entry_id` (e.g. `DOI-10.1002_smll.202311661`, `ISBN-978-0-12-457551-X`, `20261121T125651.861607Z`, `BV1YZ4b6gEjv`).
   - `annex-lib attachments`, `annex-lib edit`, and `annex-lib search` accept short `entry_id` values as well as bundle/record paths.
3. **Allowlist scanning (no filename guessing):**
   - Only bundles containing `metadata.json` and/or `summary.md` are catalog entries. Unrelated files (`assets/`, `skill/`, `*-notes.md`, chapter distillations, PDFs without `metadata.json` in a non-checked directory, etc.) are attachments or non-catalog files, never synthesized into fake records from filenames.
   - However, a bundle directory under an enabled collection that has files (such as a bare PDF) without `metadata.json` or `summary.md` reports `error` in `annex-lib check`.

## 2. Collection layouts

| Collection | `bundle` template | `entry_id` template | Record path |
| --- | --- | --- | --- |
| `DOI` | `DOI-{doi}` (`encode: {"doi": [["/", "_"], [":", "_"], ["<", "_"], [">", "_"]]}`) | `DOI-{doi}` | `DOI/DOI-<encoded_doi>/summary.md` |
| `ISBN` | `ISBN-{isbn}` | `ISBN-{isbn}` | `ISBN/ISBN-<isbn>/summary.md` |
| `Misc` | `{id}` (UTC `YYYYMMDDTHHMMSS.ffffffZ`) | `{id}` | `Misc/<id>/summary.md` |
| `SelfHosted` | `{id}` | `{id}` | `SelfHosted/<id>/summary.md` |
| `Bilibili` | `{video_id}/{author}_{published}_*` | `{video_id}` | `Bilibili/<video_id>/<author>_<YYYY-MM-DD>_<title>/summary.md` |
| `YouTube` | `{video_id}/{author}_{published}_*` | `{video_id}` | `YouTube/<video_id>/<author>_<YYYY-MM-DD>_<title>/summary.md` |
| `Vimeo` | `{video_id}/{author}_{published}_*` (`encode: {"published": ["unknown", "NA"]}`) | `{video_id}` | `Vimeo/<video_id>/<author>_<date|NA>_<title>/summary.md` |

Notes:
- **DOI bundles are flat (`DOI/DOI-<doi>/`):** PDFs, `metadata.json`, `summary.md`, and optional `*-notes.md` / `assets/` sit directly inside `DOI/DOI-<doi>/` (no nested `<JOURNAL>-<Author>-<Date>-<Title>/` subdirectory).
- **Video bundles match templates strictly:** `{author}` comes from `authors[0]`, `{published}` comes from the `YYYY-MM-DD` date prefix (or `NA` for `Vimeo` when `published` is `"unknown"`), and `*` matches a non-empty suffix. Underscores inside `{author}` (e.g. `拉斯_特维德_2026-11-19_标题`) are matched accurately by prefix.

## 3. Metadata extraction & auto-completion

- `annex_library` provides built-in PDF metadata extraction (`pypdf` offline `/Info`, XMP, and first-page DOI/ISBN/title/author extraction).
- When `annex-lib extract-metadata` or `annex-lib save` is given a PDF (or bundle directory) with incomplete required metadata:
  - By default (`local_only=False`), if a DOI or ISBN is found in the PDF or bundle path, it automatically queries Crossref / OpenLibrary to complete missing bibliography fields and records raw upstream JSON in `metadata.json["sources"]`.
  - With `--local` (`local_only=True`), no network requests are made.
  - Only `stage` (`"library"`), `captured` (today's UTC date), and `tags` (`[]`) receive automatic defaults; any still-missing bibliography fields (`title`, `authors`, `url`, `version_type`, `published`, etc.) are reported honestly as missing instead of fabricating placeholder values.

## 4. Hierarchical tags

- **Syntax:** `tags` accepts arbitrary-depth `/`-separated hierarchical tags such as `Projects/4N课题` or `Topics/Bio/Protein`.
- **Write-time cleaning:** `save`, `edit`, and `tag` clean whitespace around and inside segments and deduplicate tags by NFKC-normalised, case-insensitive comparison, preserving the first-seen display casing.
- **`check` rules:** Structural syntax errors — empty or whitespace-only segments, leading/trailing `/`, `\`, or control characters — are reported as `error` (`metadata.tags.invalid`). Non-canonical whitespace (`metadata.tags.noncanonical`) and duplicate tags (`metadata.tags.duplicate`) are reported as `warning`s.
- **Search matching:** `search --tags` (or the `tags` parameter) matches the tag and its descendants by default, so `Projects` matches `Projects`, `Projects/4N课题`, and deeper descendants. Pass `exact_tags=true` (CLI: `--exact-tags`) to match only the exact tag. Repeated tags are combined with AND.
