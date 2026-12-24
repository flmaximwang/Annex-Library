# Catalog Specification (`metadata.json` + `summary.md`)

Every catalog record lives inside a bundle directory under a collection enabled by the checkout's schema 2 [`config.json`](CATALOG-CONFIG.md). Collections are **arbitrary and config-driven**—there is no hard-coded collection list. `config.example.json` and `presets/*.json` ship example collections (`DOI`, `ISBN`, `Misc`, `SelfHosted`, `Bilibili`, `YouTube`, `Vimeo`), and the same mechanism defines custom collections (for example `Cheatsheet`, `Ops`, `Papers`) with their own bundle templates, entry-ID templates, validation fields, `kind`, and attachment directories.

`config.json` is mandatory and must be `"schema": 2`; when it is missing, malformed, or invalid the service fails loudly with `SpecError` / `invalid_config` (there is no built-in default config or `DEFAULT_CONFIG` fallback). A directory not named in `config.json["collections"]` is not a collection: scanning and `check` ignore it, the index does not contain it, and writes/edits targeting it fail with `collection_disabled`. Schema-1 checkouts upgrade through [`migration/config/1-to-2/`](../migration/config/1-to-2/README.md).

## 1. Universal bundle contract

1. **One bundle = one `metadata.json` + one `summary.md`:**
   - `metadata.json` is the single source of truth for structured catalog metadata. Its top-level holds normalized catalog fields; optional `"sources"` stores raw upstream payloads (`crossref`, `openlibrary`, `pdf`, `legacy_frontmatter`, etc.) without affecting schema validation.
   - `summary.md` sits directly inside the bundle directory and contains **pure Markdown** (no YAML frontmatter). `annex-lib save` allows omitting `body` and creates an empty `summary.md`.
   - `annex-lib check` requires **both** `metadata.json` and `summary.md` in every bundle of an enabled collection (missing either is an `error`).
2. **Short `entry_id`:**
   - Every entry carries a collection-scoped short `entry_id` rendered from `collections.<Name>.entry_id` (for example `DOI-10.1002_smll.202311661`, `ISBN-978-0-12-457551-X`, `20261121T125651.861607Z`, `BV1YZ4b6gEjv`).
   - `annex-lib attachments`, `annex-lib edit`, and `annex-lib search` accept short `entry_id` values as well as bundle/record paths.
3. **Allowlist scanning (no filename guessing):**
   - Only bundles containing `metadata.json` and/or `summary.md` are catalog entries. Unrelated files (`assets/`, `skill/`, `*-notes.md`, chapter distillations, PDFs without `metadata.json` in a non-checked directory, etc.) are attachments or non-catalog files, never synthesized into fake records from filenames.
   - However, a bundle directory under an enabled collection that has files (such as a bare PDF) without `metadata.json` or `summary.md` reports an `error` in `annex-lib check`.

## 2. Collection layouts and config-driven behavior

Each collection is defined by its entry under `collections.<Name>` in `config.json` (schema 2). The example configuration in `config.example.json` uses these layouts:

| Collection (example) | `bundle` template | `entry_id` template | `auto_id` | `assets_dir` | `kind` | Record path |
| --- | --- | --- | --- | --- | --- | --- |
| `DOI` | `DOI-{doi}` (`encode` maps `/`, `:`, `<`, `>` to `_`) | `DOI-{doi}` | — | — (bundle root) | `paper` | `DOI/DOI-<encoded_doi>/summary.md` |
| `ISBN` | `ISBN-{isbn}` | `ISBN-{isbn}` | — | — (bundle root) | `book` | `ISBN/ISBN-<isbn>/summary.md` |
| `Misc` | `{id}` | `{id}` | `utc_timestamp` | `assets` | `misc-note` | `Misc/<id>/summary.md` |
| `SelfHosted` | `{id}` | `{id}` | `utc_timestamp` | `assets` | `document` | `SelfHosted/<id>/summary.md` |
| `Bilibili` / `YouTube` | `{video_id}/{author}_{published}_*` | `{video_id}` | — | `assets` | `video-summary` | `<Platform>/<video_id>/<author>_<YYYY-MM-DD>_<title>/summary.md` |
| `Vimeo` | `{video_id}/{author}_{published}_*` (`encode`: `unknown` → `NA`) | `{video_id}` | — | `assets` | `video-summary` | `Vimeo/<video_id>/<author>_<date\|NA>_<title>/summary.md` |

These layouts are configuration, not code. Arbitrary safe single-segment collection names are accepted (nonempty, no `/`, `\`, NUL, leading/trailing whitespace, leading dot, or `.`/`..`; not `config.json`), and config validation rejects names that collide case-insensitively (`Ops` vs `ops`). Templates may place bundles at one or more path levels under `<Collection>/`; files under each collection's configured `assets_dir` are attachments, not catalog entries.

Notes:

- **DOI bundles are flat (`DOI/DOI-<doi>/`)** when configured that way: PDFs, `metadata.json`, `summary.md`, and optional `*-notes.md` / `assets/` sit directly inside `DOI/DOI-<doi>/` (no nested `<JOURNAL>-<Author>-<Date>-<Title>/` subdirectory).
- **Video bundles match templates strictly:** `{author}` comes from `authors[0]`, `{published}` comes from the `YYYY-MM-DD` date prefix (or `NA` for `Vimeo` when `published` is `"unknown"`), and `*` matches a non-empty suffix. Underscores inside `{author}` (e.g. `拉斯_特维德_2026-11-19_标题`) are matched accurately by prefix.
- **`classification`** selects a pluggable handler from `src/annex_library/classifications/` (`base` default, `doi`, `isbn`). `classification: "doi"` normalizes DOIs, skips `*-notes.md` files during scanning, enables case-insensitive DOI bundle reuse, and enables Crossref enrichment; `classification: "isbn"` validates ISBN check digits, canonicalizes ISBNs for bundle reuse/collision handling, and enables OpenLibrary enrichment. Omitted classification means the base handler with no identifier-specific behavior.
- **`auto_id`** controls IDs allocated by the service on `save` (for example `"utc_timestamp"` for `Misc`/`SelfHosted`, `"slug"`, or `"{YYYY-MM-DD}-{seq:3}"`). When the configured ID field is omitted, `save` renders it from the template; explicit IDs are accepted only when `allow_explicit` is `true` (the default). With `allow_explicit: false`, passing the ID fails with `invalid_argument`. Presets, bare date/time templates, braced tokens, and the object form (`template`, `field`, `allow_explicit`, `timezone`) are documented in [`CATALOG-CONFIG.md`](CATALOG-CONFIG.md#auto_id-reference).
- **`assets_dir`** controls where staged attachments are placed inside a bundle (`assets` in the example config; omitted means the bundle root). It is a safe bundle-relative path; staged `.md` files go to Git and everything else goes through git-annex.
- **`kind`** is recorded per collection (for example `paper`, `book`, `video-summary`) and reported in search results; omitted collections have `kind: null`.
- **`case_insensitive: true`** (set for `DOI` in the example) folds case for bundle-template validation, single-level bundle reuse, and identifier-collision checks.
- `config.example.json` is a reference template, not a built-in default; every checkout must carry its own `config.json`.

## 3. Metadata extraction & auto-completion

- `annex_library` provides built-in PDF metadata extraction (`pypdf` offline `/Info`, XMP, and first-page DOI/ISBN/title/author extraction).
- When `annex-lib extract-metadata` or `annex-lib save` is given a PDF (or bundle directory) with incomplete required metadata:
  - By default (`local_only=False`), for collections with the `doi` or `isbn` classification (or when a DOI/ISBN is available in the PDF or metadata), it automatically queries Crossref / OpenLibrary to complete missing bibliography fields and records raw upstream JSON in `metadata.json["sources"]`.
  - With `--local` (`local_only=True`), no network requests are made.
  - Only `stage` (`"library"`), `captured` (today's UTC date), and `tags` (`[]`) receive automatic defaults; any still-missing required fields for the collection's configured `required` list are reported honestly as diagnostics instead of fabricating placeholder values.
- `save` requires `metadata.collection` naming an enabled collection; the service does not infer a collection from identifiers, body, or filenames.

## 4. Hierarchical tags

- **Syntax:** `tags` accepts arbitrary-depth `/`-separated hierarchical tags such as `Projects/4N课题` or `Topics/Bio/Protein`.
- **Write-time cleaning:** `save`, `edit`, and `tag` clean whitespace around and inside segments and deduplicate tags by NFKC-normalised, case-insensitive comparison, preserving the first-seen display casing.
- **`check` rules:** Structural syntax errors — empty or whitespace-only segments, leading/trailing `/`, `\`, or control characters — are reported as `error` (`metadata.tags.invalid`). Non-canonical whitespace (`metadata.tags.noncanonical`) and duplicate tags (`metadata.tags.duplicate`) are reported as `warning`s.
- **Search matching:** `search --tags` (or the `tags` parameter) matches the tag and its descendants by default, so `Projects` matches `Projects`, `Projects/4N课题`, and deeper descendants. Pass `exact_tags=true` (CLI: `--exact-tags`) to match only the exact tag. Repeated tags are combined with AND.

## 5. Metadata field search (`--field` / `fields`)

Every top-level `metadata.json` key except `sources` is indexed as a searchable metadata field. Filter with exact, case-insensitive, NFKC-normalized key/value matches while preserving punctuation:

- **CLI:** repeat `--field KEY=VALUE` (AND across pairs), for example `annex-lib search --library /path/to/Library --field software=docker --field status=active`. `--fields '{"software": "docker"}'` accepts a JSON object (also `@file` or `-` stdin); a malformed `--field` (missing `=` or empty key) is a `usage` error with exit code 2.
- **MCP:** pass `fields: {"software": "docker", "status": "active"}` to `annex-lib-search`. Values must be nonempty strings, numbers, or booleans; keys must be nonempty strings. Non-object `fields`, invalid keys, blank/nested values, or other types fail with `invalid_argument`.
- **Matching semantics:** values match exactly after NFKC/case-fold normalization (`DOCKER` matches `docker`, `V1.2` matches `v1.2`, but `v1 2` does not match `v1.2`). Scalar list elements each match independently (`platforms: ["linux", "macos"]` matches either), booleans/numbers match their string forms (`true`, `1`), and nested objects/empty values/null are not indexed. Multiple field pairs are combined with AND and are also ANDed with every other search criterion (`doi`, `isbn`, `title`, `author`, `tags`, dates, `collection`, `text`). The matched `fields` object is echoed in the result under `query.fields`.

## 6. Observations & GPS search

Records that are observed more than once (for example a species photographed on several dates or at several locations) store those sightings in an optional top-level `observations` array in `metadata.json`. The array is validated whenever present, on any collection.

### Observation schema

Each observation is a JSON object; every field is optional and may be omitted or `null` (treated as absent), so an entry with only a `date`, or only an `asset`, is valid:

| Field | Type | Meaning |
| --- | --- | --- |
| `date` | string | Observation date, strict ISO `YYYY-MM-DD` (for example from EXIF `DateTimeOriginal`). |
| `lat` | number | WGS-84 decimal latitude in `[-90, 90]`, finite. Must be paired with `lon`. |
| `lon` | number | WGS-84 decimal longitude in `[-180, 180]`, finite. Must be paired with `lat`. |
| `alt_m` | number | Elevation in meters, finite; may be negative. |
| `gps_raw` | string | Raw GPS string as written by the camera, e.g. `28°40'32.23"N 121°25'54.54"E`. |
| `asset` | string | Relative image path inside the bundle, e.g. `assets/IMG_2018.jpeg`. |
| `source` | string | Identification source, e.g. `plantnet`, `inaturalist`, `field-photo`. |
| `score` | number | Identification confidence, finite, e.g. `0.3965`. |
| `place` | string | Optional reverse-geocoded place name, e.g. `Zhejiang, China`. |

Unknown extra keys on an observation (such as `notes`, `habitat`, `observer`, `exif`, or nested objects/lists) are allowed and preserved as written; they never produce errors or warnings.

### Validation rules

Malformed observation entries are reported as `metadata.observations.invalid` errors by `check` and rejected by `save`/`edit` (`validation_failed`):

- `date` must be a valid strict `YYYY-MM-DD` ISO date.
- `lat` and `lon` must be provided together (or both absent/null); `lat` must be a finite number in `[-90, 90]` and `lon` in `[-180, 180]`.
- `alt_m` and `score` must be finite numbers; `gps_raw`, `asset`, `source`, and `place` must be strings.
- `observations` itself must be a JSON list of objects; an empty `observations: []` array is valid.

### Index & GPS search

The Library's SQLite index (index schema v6) adds a rebuildable `entry_observations` table holding one row per observation with the parsed coordinates, date, elevation, score, asset/source/gps_raw and normalized `place`. It is rebuilt automatically when an older index schema is opened, on `annex-lib rebuild`, and by incremental refresh when bundles change.

`annex-lib search` (and `annex-lib-search`) accepts two GPS spatial filters over observations:

- `bbox`: a WGS-84 bounding box object with exactly `lat_min`, `lat_max`, `lon_min`, and `lon_max` (inclusive bounds; `lat_min <= lat_max`, `lon_min <= lon_max`). CLI: `--bbox '{...}'` accepts inline JSON, `@path/to/file.json`, or `-` for stdin.
- `near` + `radius_km`: a radius search around the `"lat,lon"` point `near` within `radius_km` kilometres (`>= 0`), using exact Haversine distance. Both must be supplied together. CLI: `--near 28.676,121.451 --radius-km 5`.

Both filters match a record when any single observation satisfies the GPS condition (an observation must satisfy `bbox` and `near` together when both are given), and each record is returned once regardless of how many observations match. `near` sorts results nearest-first; ties fall back to the normal result order. GPS filters combine with every other criterion (`doi`, `isbn`, `title`, `author`, `tags`, captured dates, `collection`, `fields`, `text`), and free-text `text` also matches observation `place` names (English and CJK). Entries without GPS coordinates never match GPS filters but still match normal filters. Invalid `bbox`/`near`/`radius_km` values fail with `invalid_argument` (a non-object `--bbox` payload is a `usage` error, exit code 2).

### Writing observations (`save` and `edit`)

- **`save`:** include `observations` in the `metadata` JSON object; pass images as `--staged-files` (absolute paths, repeatable).
- **`edit`:** patch `observations` by full-array replacement (`{"observations": [...]}`) or append one object / a list of objects with `{"observations": {"$append": ...}}`. Any other wrapper form is rejected (`validation_failed`).
- **Staged files on `edit`:** optional repeatable `--staged-files` adds files (for example EXIF-bearing JPEG photos) to the bundle's `assets_dir` (or the bundle root when `assets_dir` is unset) through `git-annex` (`.md` still commits to Git) in the same atomic commit as the `metadata.json` update. Files are copied byte-for-byte, so raw image bytes and EXIF are preserved verbatim; when the `metadata.json` update is a no-op, staged files are still committed.

```sh
annex-lib edit --path Plants/ginkgo-biloba --revision "$REVISION" \
  --field-updates '{"observations": {"$append": [{"date": "2026-06-01", "lat": 28.6765, "lon": 121.4513, "asset": "assets/IMG_2026-06.jpeg", "source": "plantnet"}]}}' \
  --staged-files /absolute/path/IMG_2026-06.jpeg
```

See [`presets/biota/README.md`](../presets/biota/README.md) for the Biota natural-history presets and full examples.
