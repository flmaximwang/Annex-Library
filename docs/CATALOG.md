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
   - `annex-lib attachments`, `annex-lib edit`, `annex-lib delete`, `annex-lib tag`, and `annex-lib search` accept short `entry_id` values as well as bundle/record paths.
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
- **MCP:** pass `fields: {"software": "docker", "status": "active"}` to `annex-lib-search`. Values must be nonempty strings, numbers, or booleans, or an operator object (`eq`, `contains`, `gt`, `gte`, `lt`, `lte`); keys must be nonempty strings. Non-object `fields`, invalid keys, blank/nested values, or other types fail with `invalid_argument`.
- **Matching semantics:** values match exactly after NFKC/case-fold normalization (`DOCKER` matches `docker`, `V1.2` matches `v1.2`, but `v1 2` does not match `v1.2`). Scalar list elements each match independently (`platforms: ["linux", "macos"]` matches either), booleans/numbers match their string forms (`true`, `1`), and nested objects/empty values/null are not indexed. Multiple field pairs are combined with AND and are also ANDed with every other search criterion (`doi`, `isbn`, `title`, `author`, `tags`, dates, `collection`, `text`). The matched `fields` object is echoed in the result under `query.fields`.
- **Nested objects and object arrays (dotted keys):** scalar sub-fields of a nested object or of the items in an object array are indexed under dotted keys `<field>.<subkey>` (for example `quotes.currency`, `observations.source`, `observations.place`, `visits.note`, `location.place`), for both `fields` filters and free-text `text` search. Arrays and nested objects themselves are preserved verbatim in `metadata.json`; arbitrary custom array-valued fields are accepted without schema errors. Custom `required` fields accept arrays, objects, numbers, and booleans as well as nonempty strings.

## 6. Array values & GPS search

There is **no hardcoded `observations` schema** in the core engine. The same generic mechanics work for any array-valued or nested-object metadata field on any collection; Biota's `observations` convention (see [`presets/biota/README.md`](../presets/biota/README.md)) is just one preset built on top of them.

### Array values & nested objects

- Arbitrary arrays and nested objects are stored in `metadata.json` (and echoed in `extra`) without special-casing field names; an entry with only one of them is valid.
- Scalar sub-fields of nested objects and object-array items are indexed into `entry_fields` under dotted keys (`<field>.<subkey>`, e.g. `quotes.currency`, `observations.source`, `visits.note`, `location.place`), so `fields` filters and free-text search match them. Nested objects/lists inside a sub-field are not indexed as scalars.
- Custom `required` fields accept arrays, objects, numbers, and booleans as well as nonblank strings; blank (`""`, whitespace-only) or `null` values fail `metadata.type.<field>`.
- `annex-lib-edit` supports `{"<field>": {"$append": <item or list>}}` on any non-immutable top-level array field: it appends one item or extends with a list. The update is validated after patching (so appending to `quotes` still enforces quote rules), and other wrapper forms or a non-list existing value are rejected (`validation_failed`).

### GPS indexing & spatial search

The Library's SQLite index (schema **v7**) adds a rebuildable `entry_gps` table holding one row per WGS-84 coordinate pair found anywhere in a record's metadata — top-level `lat`/`lon`, a nested object carrying `lat`/`lon`, or an item of any object array carrying `lat`/`lon` — together with the originating field name, item position, `lat`, `lon`, and optional `alt_m`. It is rebuilt automatically when an older index schema is opened, on `annex-lib rebuild`, and by incremental refresh when bundles change; the legacy hardcoded `entry_observations` table is dropped on rebuild.

`annex-lib search` (and `annex-lib-search`) accepts two GPS spatial filters over those coordinates:

- `bbox`: a WGS-84 bounding box object with exactly `lat_min`, `lat_max`, `lon_min`, and `lon_max` (inclusive bounds; `lat_min <= lat_max`, `lon_min <= lon_max`). CLI: `--bbox '{...}'` accepts inline JSON, `@path/to/file.json`, or `-` for stdin.
- `near` + `radius_km`: a radius search around the `"lat,lon"` point `near` within `radius_km` kilometres (`>= 0`), using an indexed bounding-box prefilter plus exact Haversine distance (antimeridian and polar safe). Both must be supplied together. CLI: `--near 28.676,121.451 --radius-km 5`.

Both filters match a record when any single coordinate pair satisfies the GPS condition (a pair must satisfy `bbox` and `near` together when both are given), and each record is returned once regardless of how many points match. `near` sorts results nearest-first; ties fall back to the normal result order. GPS filters combine with every other criterion (`doi`, `isbn`, `title`, `author`, `tags`, captured dates, `collection`, `fields`, `text`), and free-text `text` also matches dotted sub-field values such as place names (English and CJK). Entries without GPS coordinates never match GPS filters but still match normal filters. Invalid `bbox`/`near`/`radius_km` values fail with `invalid_argument` (a non-object `--bbox` payload is a `usage` error, exit code 2).

### Generic GPS & nested date validation

Validation is generic and does not require any particular field name:

- Any metadata object carrying `lat` or `lon` (top-level, a nested object, or an item of an object array) must have both as finite numbers with `lat ∈ [-90, 90]` and `lon ∈ [-180, 180]`, and optional `alt_m` finite; violations report `metadata.gps.invalid`.
- Any nested object or object-array item carrying `date` must have a strict ISO `YYYY-MM-DD` date; violations report `metadata.date.invalid`. Top-level `date` is governed by the collection's `format` rules.
- Unknown/extra fields are always preserved without error or warning. The `sources` object is exempt from GPS/date checks.

### Attachments (`staged_files`)

- **`save`:** include array/object fields (for example `observations`) in the `metadata` JSON object; pass images as `--staged-files` (absolute paths, repeatable).
- **`edit`:** patch an array field by full-array replacement (`{"<field>": [...]}`) or append one item / a list with `{"<field>": {"$append": ...}}`. Optional repeatable `--staged-files` adds files (for example EXIF-bearing JPEG photos) to the bundle's `assets_dir` (or the bundle root when `assets_dir` is unset) through `git-annex` (`.md` still commits to Git) in the same atomic commit as the `metadata.json` update.
- Files on both `save` and `edit` are copied byte-for-byte, so raw image bytes and EXIF headers are preserved verbatim; when the `metadata.json` update is a no-op, staged files are still committed.

```sh
annex-lib edit --path Plants/ginkgo-biloba --revision "$REVISION" \
  --field-updates '{"observations": {"$append": [{"date": "2026-06-01", "lat": 28.6765, "lon": 121.4513, "asset": "assets/IMG_2026-06.jpeg", "source": "plantnet"}]}}' \
  --staged-files /absolute/path/IMG_2026-06.jpeg
```

See [`presets/biota/README.md`](../presets/biota/README.md) for the Biota natural-history presets and full examples.
