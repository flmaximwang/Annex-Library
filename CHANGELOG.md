# Changelog

All notable changes to Annex Library are recorded here. Versions follow
[Semantic Versioning](https://semver.org/): the public surface is the MCP tool
set and the `annex-lib` command surface, with their arguments and result shapes.

## [0.5.0] - 2026-12-20

Annex Library moves to **config schema 2** (removing the built-in collection
whitelist and default fallback in favor of explicit, pluggable collections,
`auto_id` templates, and generic metadata field filtering), adds a persistent
Streamable HTTP MCP server, hierarchical tag browsing and atomic tag writes,
CLI search export, `annex-lib rebuild`, per-library isolated index caches, and
Windows portability fixes.

### Breaking Changes

- **Mandatory schema-2 `config.json` (no `DEFAULT_CONFIG` fallback).** Every
  Library checkout must carry a root `config.json` with `"schema": 2`. Missing
  files raise `SpecError` / `invalid_config`, and `"schema": 1` is rejected
  loudly with a pointer to `migration/config/1-to-2/`.
- **Explicit `metadata.collection` on `save`.** `annex-lib-save` / `annex-lib save`
  now requires `metadata.collection` instead of inferring collections from
  identifiers or `body`.
- **Unconfigured directories ignored by `check`.** `annex-lib check` no longer
  emits `collection.disabled` warnings for top-level directories omitted from
  `config.json`; write operations (`save`, `edit`, `tag`) targeting an
  unconfigured collection still fail with `collection_disabled`.
- **Caller-supplied IDs follow `auto_id.allow_explicit`.** Removed the global
  ban on passing `id` during `save`; `allow_explicit` defaults to `true` and can
  be set to `false` per collection.
- **SQLite index bumped to schema version 4.** Existing v3 index caches rebuild
  automatically on first access.

### Added

- **Arbitrary collections & explicit schema-2 keys.** `spec.py` accepts any safe
  single-segment directory name (rejecting path separators, hidden names,
  `config.json`, and case-insensitive duplicates). Collections declare optional
  `classification` (`"doi"` | `"isbn"`), `auto_id`, `assets_dir`, `kind`
  (nullable), and `case_insensitive` (default `false`).
- **Pluggable classification handlers (`src/annex_library/classifications/`).**
  Isolated DOI (`-notes.md` skipping, DOI normalization, Crossref enrichment,
  canonical `DOI-10.48550_arXiv.` casing) and ISBN (checksum helpers,
  hyphen-insensitive bundle reuse, OpenLibrary enrichment, `isbn.checksum`,
  `isbn.collision`) behind `base.py` (which also generalizes 2-level wildcard
  bundle uniqueness).
- **`auto_id` template engine (`src/annex_library/auto_id.py`).** Supports
  shorthand strings or objects (`template`, `field`, `allow_explicit`,
  `timezone`): named presets (`utc_timestamp`, `iso_timestamp`, `uuid4`,
  `uuid4_hex`, `uuid7`, `ulid`, `unix_ms`, `unix_s`, `slug`), bare date/time
  formats (`YYYY-MM-DD`, `YYYYMMDD`, ...), and braced composable templates
  (`{YYYY-MM-DD}-{uuid4:8}`, `{YYYY-MM-DD}-{seq:3}`, `{software}-{slug:40}`),
  with pure-stdlib RFC 9562 UUID v7 and Crockford Base32 ULID implementations.
  Idempotent `request_id` replay hashes the payload before ID generation.
- **Schema-2 presets & 1-to-2 migration tooling.** Updated
  `config.example.json` and all 7 `presets/*.json` to schema 2, added the
  `presets/cheatsheet/` bundle (`Software`, `Runbooks`, `References`), and added
  standalone `migration/config/1-to-2/migrate.py` (`--dry-run`, `--output`,
  atomic in-place upgrade) plus `migration/config/1-to-2/README.md`.
- **Generic metadata field indexing & filtering.** SQLite schema v4 adds
  `entry_fields(entry_id, field_key, value_norm)` with NFKC + strip + casefold
  normalization (preserving punctuation) for top-level scalar and list fields
  (excluding `sources` and nested dicts). All custom top-level metadata fields
  are preserved in `extra`. Added `annex-lib search --field KEY=VALUE`
  (repeatable AND), `--fields`, and MCP `fields` filtering.
- **Hierarchical tags (`annex-lib-tags` & `annex-lib-tag`).** Added tag syntax
  validation/cleaning (`save`, `edit`, `tag`, `check`), subtree matching by
  default in `search --tags` (opt out with `--exact-tags` / `exact_tags=true`),
  `annex-lib-tags` (`tags --fmt tree`), and atomic `annex-lib-tag` batch
  add/remove/replace/clear and global subtree rename.
- **CLI search export (`annex-lib search --export DIR`).** CLI-only export of
  the matched search page as directory symlinks (Unix) or `.lnk` shortcuts
  (Windows) plus `manifest.json`, with `--sync` / `--overwrite`, `--fetch`, and
  `--link-mode {auto,symlink,shortcut}`.
- **CLI `rebuild` subcommand.** `annex-lib rebuild` forces a full rescan and
  atomic in-place rebuild of the SQLite index and prints index status.
- **Per-library isolated default index cache.** `default_index_path(library_root)`
  now hashes the resolved checkout path (`<slug>-<sha256[:12]>.sqlite3`) in the
  per-user cache directory so multiple local Libraries coexist cleanly without
  needing explicit `--index`.
- **Persistent Streamable HTTP transport (`--transport http` /
  `streamable-http`).** The default transport stays `stdio`; `--transport http`
  (alias `streamable-http`) serves one long-lived server on
  `http://127.0.0.1:8765/mcp` so client sessions share a warm process, SQLite
  connection, and filesystem watchdog instead of paying Python + `mcp` startup
  (~0.56 s) and initial index adoption on every new session.
- **`HttpConfig` flags and environment variables.** `--transport` /
  `ANNEX_LIBRARY_TRANSPORT` (`stdio` default; `http` aliases
  `streamable-http`), `--host` / `ANNEX_LIBRARY_HOST` (`127.0.0.1`), `--port` /
  `ANNEX_LIBRARY_PORT` (`8765`, valid `1..65535`), `--path` /
  `ANNEX_LIBRARY_HTTP_PATH` (`/mcp`; cannot be `/health` or `/status`),
  `--token` / `ANNEX_LIBRARY_TOKEN`, `--token-file`, `--allow-remote-no-auth`,
  `--stateless` / `ANNEX_LIBRARY_STATELESS`, `--json-response`, and
  `--session-idle-timeout` (default `1800.0` seconds; `<= 0` disables idle
  expiry).
- **`/health` and `/status` endpoints.** `GET /health` is a lightweight
  unauthenticated liveness/readiness JSON check (`status` of `"ok"` or
  `"degraded"`, `service`, `version`, `transport`, `ready`, `has_error`) that
  does not scan the catalog on disk; it returns HTTP `200` when ready and HTTP
  `503` when not ready, keeping the raw `last_error` detail on authenticated
  `GET /status`. `GET /status` returns the warm server's current index status
  snapshot (`status_payload`, the same fields as `--status` / `annex-lib status`;
  it does not force a freshness check, whereas `annex-lib status` performs an
  on-demand check) and is protected by Bearer authentication when a token is
  configured.
- **Bearer token authentication and non-loopback safety check.** `--token`,
  `--token-file` (UTF-8 file with the token, `chmod 600`, overrides
  `ANNEX_LIBRARY_TOKEN`, mutually exclusive with `--token`, keeps the secret out
  of process argv), and `ANNEX_LIBRARY_TOKEN` protect `/mcp` and `/status` with
  `Authorization: Bearer <token>`. Tokens must be non-empty printable ASCII
  without whitespace or control characters (`0x21..0x7E`) and are redacted from
  error messages and `HttpConfig` representations. Binding a non-loopback host
  without a token is refused with exit code 2 unless `--allow-remote-no-auth`
  is explicitly passed and prints a warning. Loopback binds enforce explicit
  DNS-rebinding Host/Origin protection for all loopback host variants
  (`127.0.0.0/8`, `localhost`, and `::1` / `[::1]`) across `/mcp`, `/health`,
  and `/status`, rejecting invalid `Host` headers (`421`) and `Origin` headers
  (`403`).
- **Stateful and stateless session options.** Stateful MCP sessions are the
  default with a configurable `--session-idle-timeout` (default `1800.0`
  seconds); `--stateless` opts into stateless mode, useful across service
  restarts when clients do not re-initialize sessions, and `--json-response`
  returns JSON instead of an SSE stream on MCP POST responses when desired.
- **Persistent server deployment guide.** `docs/PERSISTENT-SERVER.md` documents
  quick start, every flag and environment variable, endpoints, session modes,
  security and remote access (SSH forwarding and Tailscale), complete macOS
  `launchd` LaunchAgent, Linux `systemd` user and system service units, and
  running multiple Libraries on separate ports.

### Changed

- **Lazy import preservation for `annex-lib` CLI.** `mcp` and the HTTP stack
  (`starlette`, `uvicorn`) are only loaded when running the MCP server or HTTP
  transport, so one-shot `annex-lib` CLI invocations do not pay their import
  cost or add transport dependencies to every invocation.
- **Thread-safety hardening.** `Index.meta()`, `IndexManager.is_stale()`, and
  `IndexManager.describe()` guard shared SQLite and refresh state so concurrent
  HTTP handler threads and the refresh watchdog cannot race each other.
  `GET /health` reads an atomically updated readiness tuple without blocking on
  the manager lock, writes acquire the cross-process lock before the manager
  lock to keep the lock order acyclic, and lazy index connection creation is
  guarded by the connection lock.
- **Graceful shutdown and startup logging.** The HTTP server's `SIGTERM` and
  `SIGINT` handlers stop Uvicorn and return normally, so the refresh manager is
  stopped and the process exits with status `0`; the `listening on` message is
  printed only after the bind succeeds.
- **No hardcoded default Library path.** Removed `DEFAULT_LIBRARY_ROOT`
  (`~/digitalmind/Library`) from `config.py`, `cli.py`, and verification
  scripts; `--library` or `ANNEX_LIBRARY_ROOT` is required (while `annex-lib`
  still auto-detects the Git root when run inside a Library checkout containing
  `config.json`).
- **Dynamic `edit` immutability.** `edit_record` now derives immutable fields
  from the collection's `bundle` / `entry_id` template placeholders (plus `DOI`
  when `classification == "doi"`).
- **Config-driven catalog scanning, validation, and extraction.** Removed
  hardcoded `COLLECTIONS`, `VIDEO_COLLECTIONS`, `COLLECTION_KINDS`, and
  `misc_changed` branches from `catalog.py`, `index.py`, `refresh.py`,
  `validation.py`, `writes.py`, `metadata_extract.py`, `tools.py`, and `cli.py`;
  incremental refresh and `extract-metadata` operate strictly from
  `config.json`.
- **Windows portability.** Added cross-platform file locks, `%LOCALAPPDATA%`
  default cache resolution, UTF-8 decoding for Git and remaining subprocess
  calls, and PowerShell UTF-8 `.lnk` export fallback.
- `README.md`, `docs/CATALOG-CONFIG.md`, `docs/CATALOG.md`,
  `docs/PERSISTENT-SERVER.md`, `presets/README.md`, and
  `skills/annex-library/SKILL.md` updated for v0.5.0 and schema 2.

### Fixed

- Wrapped unsafe rendered bundle path segments in `writes._prepare_save` so
  malformed template placeholder values return `validation_failed` or
  `invalid_argument` instead of leaking an uncaught `ValueError`.
- Allowed nullable object parameters (`--fields`) in CLI argument validation.
- Mapped `SpecError` during `status`, `rebuild`, `search`, `tags`, and
  `attachments` cleanly to `invalid_config`.

## [0.4.0] - 2026-12-10

Annex Library moves to declarative `config.json` configuration, unified
`metadata.json` + pure Markdown `summary.md` bundles, flattened `DOI` layout,
first-class short `entry_id` identifiers, and built-in PDF metadata
extraction with automatic Crossref/OpenLibrary enrichment.

### Added

- **Per-checkout catalog configuration (`config.json`).** A Library may carry an
  optional `config.json` that declares project-level `format` rules, enabled
  collections, `bundle` / `entry_id` templates, `encode` mappings, and
  `required` fields (`check`, `save`, `edit`, and `extract-metadata` enforce it;
  without it the built-in defaults apply). `config.example.json` is a
  ready-to-copy starting point and `docs/CATALOG-CONFIG.md` is the reference.
- **Per-collection presets.** `presets/<Collection>.json` is a complete
  single-collection `config.json` for each built-in collection (`DOI.json`,
  `ISBN.json`, `Bilibili.json`, ...); `presets/README.md` shows how to combine
  several.
- **Built-in PDF metadata extraction (`annex-lib-extract-metadata` / `extract-metadata`).**
  Uses `pypdf` offline (`/Info`, XMP, first-page DOI/ISBN/title/author) and
  automatically queries Crossref / OpenLibrary when required bibliography fields
  are missing unless `--local` (`local=true`) is passed. `save` calls this
  automatically on PDF saves.
- **Short `entry_id` as a first-class identifier.** Every collection computes a
  short `entry_id` (e.g. `DOI-10.1002_smll.202311661`, `ISBN-978-0-306-40615-7`,
  `BV1YZ4b6gEjv`) returned in search/save/edit results and accepted by
  `attachments` and `edit`.
- `annex-lib-check` returns a `config` object describing the loaded rules, and
  reports `invalid_config` for a broken file instead of ignoring it.
- **Table output for `annex-lib search`.** `--fmt table` renders one row per
  work using its matched version; `--keys` selects columns (comma-separated or
  repeated, default `title,collection,published,record_path`). JSON remains the
  default for scripts and agents.

### Changed

- **Unified `metadata.json` + pure `summary.md` bundle layout.** Replaced YAML
  frontmatter and per-collection `*-glance.md` / `<topic>.md` filenames with a
  fixed non-configurable `metadata.json` + pure Markdown `summary.md` pair in
  every bundle. `save` allows omitting `body` (creating an empty `summary.md`);
  `check` requires both files in every bundle of an enabled collection.
- **Flattened DOI layout.** DOI bundles now live directly at
  `DOI/DOI-<encoded_doi>/` instead of nesting an extra
  `<Journal>-<Author>-<Date>-<Title>/` subdirectory.
- **Allowlist bundle scanning.** Catalog scanning matches `metadata.json` /
  `summary.md` directly and no longer synthesizes records from arbitrary
  filenames.
- `annex-lib-save` and `annex-lib-edit` reject work in disabled collections
  with `collection_disabled`; `check` warns about their existing records with
  `collection.disabled` while search keeps finding them.
- `validate_metadata` validates `metadata.json` objects against `config.json`.

## [0.3.0] - 2026-12-09

Annex Library gains a scriptable entry point and an agent skill while keeping
the MCP server: both surfaces come from one tool table, and short-lived
processes can now share the SQLite index safely without rebuilding it when it
is already fresh.

### Added

- **`annex-lib` CLI.** One command per process, one JSON document on stdout,
  one exit code. `search`, `attachments`, `check`, `save` and `edit` mirror the
  MCP tools; `status` reports the resolved Library, index and freshness. The
  Library is resolved from `--library`, then `$ANNEX_LIBRARY_ROOT`, then the Git
  root of the current directory when it looks like a Library, then
  `~/digitalmind/Library`. Object arguments accept inline JSON, `@file` or
  stdin, and `--version` prints the package version.
- **One tool table.** `src/annex_library/tool_table.py` now defines each tool's
  name, parameters and description once; MCP registration and the argparse CLI
  are generated from it, so the two surfaces cannot drift.
- **`annex-library` skill.** `skills/annex-library/SKILL.md` documents what
  `--help` cannot: what counts as a record, the write and retry contract,
  validation rules, exit codes and which Library is in use. It declares a
  minimum CLI version of 0.3.0.
- **Measured CLI latency.** `docs/measurements-cli-latency.md` records the
  measurement method, machine, Library and per-case sample sizes.

### Changed

- The MCP tools and `annex-lib` subcommands now come from one tool table and
  return the same JSON payloads, so a call made through either surface is
  validated and reported identically.
- The version reported by `annex-lib --version`, `--status` and MCP
  `serverInfo` is 0.3.0.

### Fixed

- **Cross-process index writes.** Index writers serialize with `fcntl.flock` on
  `<index>.lock` (the same pattern as the Library write lock). A rebuild is
  written in place in one transaction, so concurrent CLI processes and a live
  MCP server cannot interleave rebuilds or invalidate a reader's snapshot.
- **No rebuild for a fresh index.** A new process adopts an existing index when
  its stored snapshot digest matches the catalog, instead of rebuilding on every
  invocation. The check is repeated under the cross-process lock, so
  simultaneous stale rebuilds collapse into one.

### Performance

Measured on 2026-12-09 on the 2,386-work Library: a warm `status` run fell from
about 1.58 s to 0.93 s and a warm `search` from about 1.65 s to 0.77 s. A missing
or stale index still costs one full build (about 1.5 s wall clock including
startup). Figures and method: `docs/measurements-cli-latency.md`.

## [0.2.0] - 2026-11-26

The catalog can now be written to, not just read: `annex-lib-save` covers all
seven collections, `annex-lib-edit` patches existing records, and ISBN becomes a
first-class search criterion.

### Added

- **Saving for every collection.** `annex-lib-save` writes `DOI`, `ISBN`,
  `Misc`, `SelfHosted`, `Bilibili`, `YouTube` and `Vimeo`, each with the layout
  the catalog already documents: a `<source>-glance.md` at the DOI, ISBN or
  SelfHosted bundle root, a `summary.md` in a video bundle, a `<title>.md` in a
  Misc timestamp bundle, and attachments under the bundle (`assets/` for Misc,
  video and SelfHosted).
- **Markdown attachments are Git text.** A staged `.md` file is committed as an
  ordinary Git blob instead of going through git-annex; every other attachment
  keeps `git annex add --force-large`. Commit replay compares Markdown by
  content hash, so re-staging the same file reuses it and a different file at the
  same path is a `conflict`.
- **ISBN metadata.** `isbn` is validated for its 10- or 13-digit check digit and
  normalised without losing the caller's hyphens; an existing canonical
  `ISBN-<isbn>` directory is reused for the same digits. Books accept the Zotero
  field set (`publisher`, `edition`, `language`, `series`, `series_number`,
  `volume`, `number_of_volumes`, `place`, `pages`, `short_title`, `doi`,
  `work_id`, `version_type`), an empty `url`, and `published` as `YYYY` or
  `YYYY-MM` in addition to a full date.
- **ISBN and SelfHosted glance records.** A `<source>-glance.md` in those bundles
  is now the catalog record; Markdown beside it (chapter distillation) stays an
  attachment. A bundle without a glance is still indexed from its archived
  filenames and reports a warning.
- **`annex-lib-search(isbn=…)`.** ISBN matching ignores hyphens and spaces in
  both directions, and free text also matches stored identifiers. Legacy books
  with no glance expose the ISBN derived from their directory name, which is what
  makes the 197 production ISBN bundles searchable at all.
- **`annex-lib-edit`.** `field_updates` patches the YAML of the record at `path`
  against the expected content `revision`, with `request_id` replay.
- **`annex-lib-check` with a documented severity rule.** A structurally invalid
  ISBN directory is an error only when the bundle carries a record; existing
  books without one degrade to a warning, so a legacy checkout still passes.
- **Batched annex availability.** `include_local_status` now asks git-annex once
  for the whole result page (`git annex find --batch`) instead of per attachment,
  through the new `annex_present_paths` helper.
- `scripts/verify-crx1.py` and `scripts/verify-v1.py`: acceptance runs of the real
  stdio MCP server against the production checkout and against disposable
  fixtures.

### Changed

- The reported `version` in MCP `serverInfo` is now the package version
  (`0.1.0` was hard-coded as an empty string, so clients never saw one).
- Incremental refresh follows the checkout's changed bundles instead of
  rebuilding the whole index, and `search` reads under one index snapshot.
- `annex-lib-save` requires `metadata.collection` for the video collections and
  SelfHosted, and infers it from `doi`, `isbn` or `body` otherwise. `metadata.body`
  is always required; the server allocates `Misc` and `SelfHosted` ids itself.

### Fixed

- An attachment named like a record (`<source>-glance.md` beside the record in an
  ISBN or SelfHosted bundle) is rejected as a `conflict` instead of creating a
  second, competing record.
- A video save without `metadata.collection` reports `invalid_argument` instead
  of silently becoming a Misc note.
- A stale ISBN directory with an unverified suffix (for example
  `ISBN-978-0-306-40615-7-ABC123`) blocks the save with `conflict` rather than
  being ignored.
- `edit_record` protects `isbn`, like the other identifiers, from being changed.

### Removed

- The internal `skip_markdown` switch on catalog attachment scanning. Markdown is
  excluded only when it is the record itself.

## [0.1.0] - 2026-11-22

First release: `annex-lib-search`, `annex-lib-attachments` and `annex-lib-check`
over a disposable SQLite index built from the checkout. Saving and editing were
planned but not implemented.
