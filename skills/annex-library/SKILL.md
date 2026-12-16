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
annex-lib --version    # must be 0.4.0 or newer
```

`uv` does **not** provide git-annex. A missing git-annex blocks
`attachments --refresh-local` and any save with a non-`.md` staged file
(`git_failed`); install it (Homebrew, apt, …) before those operations. Saves with
only Markdown attachments do not invoke git-annex.

## 1. Which Library is being used?

Resolution order, first match wins:

1. `--library PATH` (accepted before or after the subcommand)
2. `$ANNEX_LIBRARY_ROOT`
3. the Git root of the current directory, **if** that root contains `config.json` or a catalog collection directory

Outside a Library checkout, `--library` or `$ANNEX_LIBRARY_ROOT` is required.
Always confirm the resolved checkout before any write:

```sh
annex-lib status --library /path/to/Library
```

The SQLite index defaults to a per-user cache and must live **outside** the
checkout. `--index` (or `$ANNEX_LIBRARY_INDEX`) selects another path; a path
inside the Library is a `config` error (exit 2).

## 2. Command surface

| Command | Purpose |
| --- | --- |
| `search` | Find works/versions by DOI, ISBN, title, author, tags, captured dates, collection or free text. |
| `attachments` | List one bundle's tracked attachments and local availability by path or short `entry_id`. |
| `check` | Read-only structural validation of one path or the whole checkout against `config.json`. |
| `save` | Archive one prepared bundle (`metadata.json` + `summary.md`) in any collection. |
| `edit` | Patch `metadata.json` of one existing record by path or short `entry_id`. |
| `extract-metadata` | Extract PDF metadata locally and optionally look up Crossref / OpenLibrary. |
| `status` | Report the resolved Library, index and freshness. |

`--metadata` and `--field-updates` take inline JSON, `@path/to/file.json`, or `-`
for stdin. `--tags` and `--staged-files` are repeatable for lists. `search` also
accepts `--fmt table` with `--keys title,collection,...` for a human-readable
listing; automation should keep the default JSON.

## 3. What counts as a record

Every enabled collection uses `metadata.json` + `summary.md` directly inside its
bundle directory (non-configurable):

| Collection | Bundle path | Short `entry_id` | Everything else |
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
* **`check` enforces pairs:** every bundle in an enabled collection must have
  both `metadata.json` and `summary.md` (an empty `summary.md` is valid);
  missing either or leaving bare files without `metadata.json` is an `error`.
* **Short `entry_id` is first-class:** `search` reports `matched_version` and
  `version.entry_id` as the short ID (`DOI-10.1002_smll.202311661`,
  `ISBN-978-0-306-40615-7`, `BV1YZ4b6gEjv`, etc.). `attachments` and `edit`
  accept either a path or short `entry_id`.

## 4. Reading

### search

* At least one criterion is required. Dates are ISO and inclusive; `tags` combine
  with AND; `collection` accepts one name or a comma-separated list.
* `limit` is 1–100 (default 20); `offset` is non-negative.
* ISBN matching ignores hyphens and spaces; free `text` also matches stored
  identifiers such as ISBN.
* Each version carries `entry_id`, `record_path`, `revision` (Git blob SHA-1 of
  `metadata.json`), `bundle`, `collection`, `kind`, `attachments`, and `extra`
  (including `metadata_path` and any `sources`).

### attachments & check

* `attachments --entry-id <id>` or `--path <path>` returns tracked attachments
  (`--refresh-local` re-probes git-annex).
* `check --path <relative path>` validates structure and `config.json` rules.
  When `config.json` is absent, built-in defaults apply; broken `config.json`
  never falls back silently (`invalid_config`).

## 5. Writing

### 5.1 `--request-id` is mandatory in practice

Always pass `--request-id` (1–256 chars) on `save` and `edit`. Reuse the exact
same `--request-id` and payload on retry (`replayed: true` on committed replay).
Reusing a `request_id` with a different payload fails with `conflict`.

### 5.2 save & extract-metadata

`--metadata` is a JSON object:

* `body` is **optional**. When omitted or empty, `save` creates an empty
  `summary.md`; otherwise `body` is written to pure Markdown `summary.md`.
* `collection` is required for `Bilibili`, `YouTube`, `Vimeo`; inferred from
  `doi` (`DOI`), `isbn` (`ISBN`), staged PDF identifiers, or `body` (`Misc`)
  when omitted (pass `SelfHosted` explicitly when saving non-DOI/ISBN PDFs with
  or without a body if you want `SelfHosted` rather than `Misc`).
* Never pass `id` for `Misc` or `SelfHosted`; the service allocates the UTC
  timestamp ID.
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
* Placement: `DOI`/`ISBN` at the bundle root; `Misc`, `SelfHosted`, and videos
  under `assets/`.

### 5.3 edit

* `--path` accepts `entry_id`, `bundle`, `metadata_path`, or `record_path`.
* `--revision` must match the `revision` from `search` (SHA-1 of `metadata.json`).
* `--field-updates` patches `metadata.json` only; `summary.md` is untouched.
* Identifiers (`doi`, `DOI`, `id`, `pmid`, `arxiv_id`, `video_id`, `isbn`) are
  immutable (`invalid_argument`).

## 6. Output & exit codes

| Exit | `error.code` | Meaning |
| --- | --- | --- |
| 0 | — | Success. |
| 1 | `invalid_argument` | Bad argument, immutable identifier, `id` passed, invalid DOI/ISBN/revision. |
| 1 | `not_found` | No record for the path or `entry_id`. |
| 1 | `conflict` | Stale revision, existing different record/attachment, dirty Git state. |
| 1 | `validation_failed` | Metadata violates `config.json` or built-in catalog rules. |
| 1 | `collection_disabled` | `config.json` does not enable this collection. |
| 1 | `invalid_config` | `config.json` is unreadable or malformed. |
| 2 | `usage` / `config` | Bad CLI syntax or missing Library / invalid `--index`. |
