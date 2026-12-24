---
name: annex-library
description: Search, inspect, and write a local Annex Library (a git-annex catalog of papers, books, videos and self-hosted documents) with the annex-lib CLI. Use when asked to archive or save a paper, book, video or document; extract PDF metadata; edit catalog metadata; find a record or its attachments by path or short entry_id; or when the user mentions Annex Library, DOI/ISBN bundles, or the Annex Library MCP service.
---

# Annex Library

An Annex Library is a Git + git-annex checkout where every catalog entry is a
pair at the bundle root: `metadata.json` (structured metadata, single source of
truth) and `summary.md` (pure Markdown, no YAML frontmatter). `annex-lib` is
the one-shot CLI: one command per process, one JSON document on stdout, one
exit code. The `annex-lib-*` MCP tools are generated from the same tool table,
so the rules below apply to both surfaces; the CLI subcommand is the tool name
without the `annex-lib-` prefix.

This skill carries the rules `--help` cannot: what is a record, what a write
requires, and how to retry. For flags and defaults, run `annex-lib <cmd> --help`.

## 0. Preflight every session

```sh
command -v git-annex   # must print a path
annex-lib --version    # must be 0.5.0 or newer
```

`uv` does **not** provide git-annex. A missing git-annex blocks
`attachments --refresh-local` and any save with a non-`.md` staged file
(`git_failed`); install it (Homebrew, apt, …) before those operations. Saves with
only Markdown attachments do not invoke git-annex.

## 1. Which Library is being used?

Resolution order, first match wins:

1. `--library PATH` (accepted before or after the subcommand)
2. `$ANNEX_LIBRARY_ROOT`
3. the Git root of the current directory, **if** `looks_like_library(root)` is true — that root is a Git checkout (`.git`) carrying a schema 2 `config.json`

Outside a Library checkout, `--library` or `$ANNEX_LIBRARY_ROOT` is required. A
directory without `.git` or without `config.json` is not auto-detected as a
Library; pass `--library` explicitly.
Always confirm the resolved checkout before any write:

```sh
annex-lib status --library /path/to/Library
```

The SQLite index defaults to a per-library file (`<name>-<sha256[:12]>.sqlite3`)
inside the per-user cache directory so multiple Libraries never collide, and it
must live **outside** the checkout. `--index` (or `$ANNEX_LIBRARY_INDEX`)
selects another path; a path inside the Library is a `config` error (exit 2).

### `config.json` is mandatory (schema 2)

Every Library root must contain a schema 2 `config.json`. It defines the
enabled collections (arbitrary safe single-segment names), their `bundle` /
`entry_id` templates, `format` / `required` rules, `classification` handler,
`auto_id`, `assets_dir`, and `kind`. There is **no built-in default config and
no `DEFAULT_CONFIG` fallback**: a missing, unreadable, malformed, or schema-1
`config.json` fails loudly with `invalid_config` (`SpecError` in library code)
and never silently applies defaults. Start from `config.example.json` or a
preset under `presets/`. Schema-1 checkouts must be migrated with
[`migration/config/1-to-2/`](../../migration/config/1-to-2/README.md):

```sh
./migration/config/1-to-2/migrate.py /path/to/Library --dry-run
./migration/config/1-to-2/migrate.py /path/to/Library
```

## 2. Command surface

| Command | Purpose |
| --- | --- |
| `search` | Find works/versions by DOI, ISBN, title, author, hierarchical tags, captured dates, collection, metadata field filters (`--field` / `--fields` / MCP `fields`, including dotted `field.subkey`), free text, or GPS bounds over any GPS-bearing metadata (`--bbox`, or `--near lat,lon --radius-km <km>`). |
| `tags` | List the hierarchical tag tree with direct/subtree counts; filter with `--prefix` / `--collection` (CLI-only `--fmt tree`). |
| `tag` | Add, remove, replace (`--set-tags`), or clear tags on one or more entries by `--paths`, or globally rename a tag subtree with `--rename-from` + `--rename-to`. |
| `attachments` | List one bundle's tracked attachments and local availability by path or short `entry_id`. |
| `check` | Read-only structural validation of one path or the whole checkout against `config.json`. |
| `save` | Archive one prepared bundle (`metadata.json` + `summary.md`) in any collection. |
| `edit` | Patch `metadata.json` of one existing record by path or short `entry_id`. |
| `delete` | Delete one or more catalog bundles in one atomic Git commit (`git rm` only) with mandatory per-entry `revision` checks. |
| `extract-metadata` | Extract PDF metadata locally and optionally look up Crossref / OpenLibrary. |
| `status` | Report the resolved Library, index and freshness. |
| `rebuild` | Force a full rescan and atomic rebuild of the SQLite index, then print status. |

`--metadata`, `--field-updates`, `--fields`, and `--bbox` take inline JSON,
`@path/to/file.json`, or `-` for stdin. `--tags`, `--staged-files`, `--paths`,
`--revisions`, `--add`, `--remove`, and `--set-tags` are repeatable for lists. `search` also
accepts repeatable `--field KEY=VALUE` filters and CLI-only `--fmt table` with
`--keys title,collection,...` for a human-readable listing; `tags` accepts
CLI-only `--fmt tree`; automation should keep the default JSON.

## 3. What counts as a record

Every enabled collection uses `metadata.json` + `summary.md` directly inside its
bundle directory (non-configurable filenames). Collection names, bundle/path
templates, attachment placement, kinds, and ID allocation all come from schema
2 `config.json`—there is no hard-coded collection whitelist. Example collection
layouts shipped in `config.example.json`:

| Collection (example) | Bundle path | Short `entry_id` | Everything else |
| --- | --- | --- | --- |
| `DOI` | `DOI/DOI-<doi with "/" → "_">/` | `DOI-<encoded_doi>` | `*-notes.md`, `skill/**`, `assets/**`, the PDF |
| `ISBN` | `ISBN/ISBN-<isbn>/` | `ISBN-<isbn>` | chapter distillations, other Markdown, PDFs |
| `SelfHosted` | `SelfHosted/<UTC timestamp>/` | `<id>` | `assets/**`, other files |
| `Misc` | `Misc/<YYYYMMDDTHHMMSS.ffffffZ>/` | `<id>` | `assets/**` |
| `Bilibili` / `YouTube` / `Vimeo` | `<Platform>/<video_id>/<author>_<YYYY-MM-DD|NA>_<title>/` | `<video_id>` | `assets/**` (transcripts, `.seg/**`, etc.) |

Rules that follow from this:

* **Allowlist scanning:** only bundles containing `metadata.json` are catalog
  entries. Unrelated files (`assets/`, `skill/`, `*-notes.md`, chapter folders)
  are attachments or non-catalog files, never guessed into entries from filenames.
  Top-level directories not named in `config.json["collections"]` are ignored
  quietly by scanning/`check`; targeting them in a write or edit fails with
  `collection_disabled`.
* **`check` enforces pairs:** every bundle in an enabled collection must have
  both `metadata.json` and `summary.md` (an empty `summary.md` is valid);
  missing either or leaving bare files without `metadata.json` is an `error`.
* **Short `entry_id` is first-class:** `search` reports `matched_version` and
  `version.entry_id` as the short ID (`DOI-10.1002_smll.202311661`,
  `ISBN-978-0-306-40615-7`, `BV1YZ4b6gEjv`, etc.). `attachments` and `edit`
  accept either a path or short `entry_id`.
* **Configured behavior:** `classification` (`"doi"` / `"isbn"`, or omitted for
  the base handler in `src/annex_library/classifications/`) selects
  identifier-specific scanning, validation, bundle reuse, and enrichment;
  `auto_id` controls service-allocated IDs; `assets_dir` places staged
  attachments inside the bundle (omitted = bundle root); `kind` is recorded per
  collection; `case_insensitive` folds case for template matching/collisions.
  See [`docs/CATALOG-CONFIG.md`](../../docs/CATALOG-CONFIG.md).

## 4. Reading

### search

* At least one criterion is required. Dates are ISO and inclusive; `tags` combine
  with AND; `collection` accepts one name or a comma-separated list.
* `limit` is 1–100 (default 20); `offset` is non-negative.
* ISBN matching ignores hyphens and spaces; free `text` also matches stored
  identifiers such as ISBN and dotted sub-field values such as observation
  `place` names.
* GPS spatial filters search every WGS-84 coordinate pair anywhere in a
  record's metadata — top-level `lat`/`lon`, a nested object, or any object
  array whose items carry `lat`/`lon` (see
  [`docs/CATALOG.md`](../../docs/CATALOG.md#6-array-values--gps-search)):
  `--bbox '{"lat_min": .., "lat_max": .., "lon_min": .., "lon_max": ..}'`
  matches coordinates inside an inclusive WGS-84 bounding box;
  `--near lat,lon --radius-km <km>` matches coordinates within `km`
  kilometres of the point (Haversine distance, nearest-first ordering). Both
  must be given together for a radius search, and both combine with every
  other filter (`--title`, `--tags`, `--collection`, `--field` / `--fields`,
  `--text`, dates, …). A record matches when any single coordinate pair
  satisfies the GPS condition, and entries without coordinates never match GPS
  filters.
* `--field` / `--fields` keys may be dotted `<field>.<subkey>` to address
  scalar sub-fields of nested objects and object arrays (see below); free text
  also matches those nested/array scalar values.
* `--tags` accepts hierarchical `/`-separated tags of arbitrary depth and
  combines repeated tags with AND. By default each tag matches that tag and its
  descendants (`Projects` matches `Projects` and `Projects/4N课题`); pass
  `--exact-tags` (`exact_tags=true`) to match only the exact tag.
* Metadata field filters match exact, case-insensitive, NFKC-normalized
  key/value pairs while keeping punctuation significant (so `V1.2` matches
  `v1.2` but `v1 2` does not). CLI: repeat `--field KEY=VALUE` for AND-combined
  filters (for example `--field software=docker --field status=active`), or
  pass one JSON object with `--fields '{"software": "docker"}'`. MCP:
  `fields={"software": "docker"}`. Dotted keys address scalar sub-fields of
  nested objects and object arrays (`<field>.<subkey>`, for example
  `observations.source`, `visits.note`, `quotes.currency`, `location.place`),
  and free text also matches those nested/array scalar values. Scalar list
  elements match individually; booleans/numbers match their string forms;
  nested objects, blank values, and null are not indexed. Non-object `fields`,
  invalid keys, or non-scalar/blank values fail with `invalid_argument`. A
  malformed `--field` (missing `=` or empty key) is a `usage` error with exit
  code 2.
* Each version carries `entry_id`, `record_path`, `revision` (Git blob SHA-1 of
  `metadata.json`), `bundle`, `collection`, `kind`, `attachments`, and `extra`
  (including `metadata_path` and any `sources`).

### tags

* `tags` lists the hierarchical tag tree with per-node `direct_count` and
  subtree `total_count`, plus a flat `tags` list.
* `--prefix <tag>` limits the result to the subtree rooted at that tag;
  `--collection` filters by one collection name or a comma-separated list.
* `--fmt tree` is CLI-only and renders an indented human-readable tree instead
  of the default JSON payload.

### search export (CLI-only)

* `search --export <dir>` is **CLI-only** and is NOT an MCP tool parameter. It
  exports strictly the current search page (`--limit` / `--offset`) and each
  work's `matched_version` as `<out>/<Collection>/<safe_entry_id>[.lnk]`
  directory symlinks (Unix) or Windows `.lnk` shortcuts pointing to the Library
  bundle, plus an atomically written `manifest.json`.
* Missing local git-annex blobs are still included in the linked bundle and
  reported in `manifest.json`; the export directory must live outside the
  Library checkout.
* `--sync` / `--overwrite` refreshes an existing non-empty export by removing
  only previously managed links recorded in `manifest.json`.
* `--fetch` runs `git annex get` for missing annex-tracked attachments before
  writing `manifest.json`; `--link-mode {auto,symlink,shortcut}` selects the
  link representation (`auto` picks symlink on Unix and shortcut on Windows).

### attachments & check

* `attachments --entry-id <id>` or `--path <path>` returns tracked attachments
  (`--refresh-local` re-probes git-annex).
* `check --path <relative path>` validates structure and `config.json` rules.
  `config.json` is mandatory (schema 2); when it is missing, broken, or
  schema-1 there is no default/fallback and the command fails with
  `invalid_config`. Unconfigured top-level directories are ignored quietly.

## 5. Writing

### 5.1 `--request-id` is mandatory in practice

Always pass `--request-id` (1–256 chars) on `save`, `edit`, `delete`, and `tag`. Reuse the
exact same `--request-id` and payload on retry (`replayed: true` on committed
replay). Reusing a `request_id` with a different payload fails with `conflict`.

### 5.2 save & extract-metadata

`--metadata` is a JSON object:

* `body` is **optional**. When omitted or empty, `save` creates an empty
  `summary.md`; otherwise `body` is written to pure Markdown `summary.md`.
* `collection` is **mandatory on every save** (`metadata.collection` names an
  enabled collection in `config.json`); there is no inference from `doi`,
  `isbn`, staged files, or `body`. Omission fails `invalid_argument`; an
  unconfigured collection fails `collection_disabled`.
* **`auto_id` and explicit IDs:** when the collection configures `auto_id`,
  omitting its configured ID field (the `field` key, defaulting to the first
  `entry_id` placeholder, e.g. `id`) makes the service allocate it from the
  configured preset/template (`utc_timestamp`, `{YYYY-MM-DD}-{seq:3}`,
  `{slug}`, etc.). Passing an explicit ID is allowed only when
  `allow_explicit` is `true` (the default) and must satisfy the configured
  format rules; when `allow_explicit: false`, passing that field fails
  `invalid_argument`.
* **PDF auto-extraction:** if `--staged-files` includes a `.pdf` and bibliography
  fields are incomplete, `save` runs local PDF extraction (`/Info`, XMP, first
  pages) and automatically queries Crossref (for DOI) or OpenLibrary (for ISBN)
  to fill missing fields and store upstream payloads under `metadata.json["sources"]`.
  Pass `--local` (`local=true`) to disable network lookup.
* Only `stage="library"`, `captured=<UTC today>`, and `tags=[]` receive safe
  defaults; unrecoverable required fields fail honestly with
  `validation_failed` and a `diagnostics` list — never fabricate placeholder values.

Attachments (`--staged-files`, repeated):

* `*.md` (case-insensitive) goes to Git; all other files go to `git-annex`.
* Placement follows the collection's configured `assets_dir`: when set (for
  example `assets` for `Misc`, `SelfHosted`, and videos in
  `config.example.json`) attachments go under `<bundle>/<assets_dir>/`; when
  omitted (`DOI`/`ISBN` in the example config) they go at the bundle root.

### 5.3 edit

* `--path` accepts `entry_id`, `bundle`, `metadata_path`, or `record_path`.
* `--revision` must match the `revision` from `search` (SHA-1 of `metadata.json`).
* `--field-updates` patches `metadata.json` only; `summary.md` is untouched.
* Immutability is derived dynamically from the collection's active
  `config.json`: every placeholder in its `bundle` and `entry_id` templates is
  immutable (`invalid_argument`), and `DOI` is also immutable when
  `classification: "doi"`. That covers `doi` for DOI, `isbn` for ISBN, `id` for
  `Misc`/`SelfHosted`, `video_id`/`author`/`published` for video templates,
  and any custom template fields; it is not a fixed global identifier list.
  All other metadata fields can be patched.
* **Appending to arrays:** patch any non-immutable array field with
  `--field-updates '{"<field>": {"$append": <item or list>}}'`
  to append one item or extend with a list (for example
  `{"observations": {"$append": <observation object or list>}}`,
  `{"visits": {"$append": {...}}}`); `{"<field>": [...]}` replaces the array
  wholesale. Other wrapper forms or a non-list existing value are rejected
  (`validation_failed`).
* **Generic GPS & date validation:** any metadata object carrying `lat`/`lon`
  (top-level, nested object, or object-array item) must provide both as finite
  numbers with `lat ∈ [-90, 90]` and `lon ∈ [-180, 180]`, and optional `alt_m`
  finite (`metadata.gps.invalid`); any nested object or object-array item
  carrying `date` must be strict ISO `YYYY-MM-DD` (`metadata.date.invalid`).
  Unknown fields are allowed and preserved.
* **Staged files on edit:** the optional, repeatable `--staged-files`
  (absolute paths) adds files — for example EXIF-bearing photos into
  `assets/` via `git-annex` (`.md` still commits to Git) — in the same atomic
  commit as the `metadata.json` update. Files are copied byte-for-byte, so
  raw image bytes and EXIF are preserved verbatim. Placement follows the
  collection's `assets_dir` (bundle root when unset).

### 5.4 tag

* `--paths` accepts a short `entry_id`, bundle path, `summary.md`, or
  `metadata.json` path; repeat it for batch updates.
* Mutations: `--add`, `--remove` (exact case/NFKC-insensitive match),
  `--set-tags`, or `--clear`. `--set-tags` and `--clear` are mutually exclusive
  with each other and with `--add` / `--remove`.
* Optional `--revision` is a 40-hex SHA-1 of `metadata.json` and is only
  allowed with a single `--paths` entry.
* Global subtree rename: pass `--rename-from` + `--rename-to` (mutually
  exclusive with `--paths`, mutations, and `--revision`). It renames the exact
  tag and cascades to every descendant across matching entries, preserving the
  remaining segment casing.
* `--request-id` is mandatory; all modified `metadata.json` files are committed
  in one atomic Git commit.

### 5.5 delete

* `--paths` accepts a short `entry_id`, bundle path, `summary.md`, or
  `metadata.json` path; repeat it for batch deletion in one atomic Git commit.
* `--revisions` is required and pairs positionally 1-to-1 with `--paths`: each
  value must be the 40-hex `revision` (`metadata.json` Git blob SHA-1) returned
  by `search`. Length mismatches or conflicting revisions for the same bundle
  fail with `invalid_argument`; stale revisions fail with `conflict`.
* Deletion runs `git rm` only and commits the removal of all tracked files in
  each targeted bundle, pruning any empty bundle/parent directories afterwards.
  Git history and git-annex objects are preserved so deletions can be recovered
  with `git revert` (or cleaned later via `git annex unused`).
* Any targeted bundle with uncommitted local changes or untracked files fails
  with `conflict` without modifying anything; unrelated dirty files elsewhere in
  the checkout are untouched.
* Pass `--request-id` for replay-safe retries: retrying with the same
  `request_id`, `paths`, and `revisions` after a committed deletion returns
  `replayed: true` with the committed locator even though the bundles are no
  longer on disk.

## 6. Output & exit codes

| Exit | `error.code` | Meaning |
| --- | --- | --- |
| 0 | — | Success. |
| 1 | `invalid_argument` | Bad argument, missing `collection`, forbidden explicit `auto_id`, immutable template field, invalid DOI/ISBN/revision/fields. |
| 1 | `not_found` | No record for the path or `entry_id`. |
| 1 | `conflict` | Stale revision, existing different record/attachment, dirty Git state. |
| 1 | `validation_failed` | Metadata violates `config.json` or built-in catalog rules. |
| 1 | `collection_disabled` | `config.json` does not enable this collection. |
| 1 | `invalid_config` | `config.json` is missing, unreadable, malformed, or schema-1 (no `DEFAULT_CONFIG` fallback). |
| 1 | `export_conflict` | Export destination is non-empty without `--sync`/`--overwrite`, its `manifest.json` is invalid/unsafe, or a managed link cannot be refreshed safely. |
| 1 | `annex_fetch_failed` | `--fetch` could not run `git annex get` for missing annex-tracked attachments. |
| 1 | `annex_status_failed` | Unable to query git-annex availability for attachments. |
| 2 | `usage` / `config` | Bad CLI syntax or missing Library / invalid `--index`. |
