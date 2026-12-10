---
name: annex-library
description: Search, inspect, and write a local Annex Library (a git-annex catalog of papers, books, videos and self-hosted documents) with the annex-lib CLI. Use when asked to archive or save a paper, book, video or document; edit catalog metadata; find a record or its attachments; or when the user mentions Annex Library, DOI/ISBN bundles, glances, or the Annex Library MCP service.
---

# Annex Library

An Annex Library is a Git + git-annex checkout whose catalog is Markdown with
YAML frontmatter. `annex-lib` is the one-shot CLI: one command per process, one
JSON document on stdout, one exit code. The `annex-lib-*` MCP tools are generated
from the same tool table, so the rules below apply to both surfaces; the CLI
subcommand is the tool name without the `annex-lib-` prefix.

This skill carries the rules `--help` cannot: what is a record, what a write
requires, and how to retry. For flags and defaults, run `annex-lib <cmd> --help`.

## 0. Preflight every session

```sh
command -v git-annex   # must print a path
annex-lib --version    # must be 0.3.0 or newer
```

**Minimum CLI version: 0.3.0** — the first release that includes the `annex-lib`
entry point. The command landed after the v0.2.0 tag, so v0.2.0 and older predate
it entirely. `--version` prints a bare version string. If the command is missing
or the reported version is lower, stop and install or upgrade; do not guess flags
from an older build.

```sh
# Install once
uv tool install git+https://github.com/flmaximwang/Annex-Library.git

# Or run without installing
uvx --from git+https://github.com/flmaximwang/Annex-Library.git annex-lib --version
```

`uv` does **not** provide git-annex. A missing git-annex blocks
`attachments --refresh-local` and any save with a non-`.md` staged file
(`git_failed`); install it (Homebrew, apt, …) before those operations. Saves with
only Markdown attachments do not invoke git-annex.

## 1. Which Library is being used?

Resolution order, first match wins:

1. `--library PATH` (accepted before or after the subcommand)
2. `$ANNEX_LIBRARY_ROOT`
3. the Git root of the current directory, **if** that root contains a catalog
   collection directory (otherwise this step is skipped silently)
4. `~/digitalmind/Library`

Because step 3 can fall through silently, always confirm the resolved checkout:

```sh
annex-lib status --library /path/to/Library
```

`status` prints `library_root`, `index_path`, entry counts and `stale`. Check
`library_root` before any write. For a project Library, pass `--library`
explicitly or export `ANNEX_LIBRARY_ROOT`; do not rely on the cwd fallback.

The SQLite index defaults to a per-user cache and must live **outside** the
checkout. `--index` (or `$ANNEX_LIBRARY_INDEX`) selects another path; a path
inside the Library is a `config` error (exit 2). The index records which checkout
it belongs to and rebuilds when pointed at a different one, so reusing one cache
across Libraries is safe but wastes a rebuild.

## 2. Command surface

| Command | Purpose |
| --- | --- |
| `search` | Find works/versions by DOI, ISBN, title, author, tags, captured dates, collection or free text. |
| `attachments` | List one bundle's tracked attachments and local availability. |
| `check` | Read-only structural validation of one path or the whole checkout. |
| `save` | Archive one prepared record in any collection. |
| `edit` | Patch the YAML of one existing record. |
| `status` | Report the resolved Library, index and freshness. |

`--metadata` and `--field-updates` take inline JSON, `@path/to/file.json`, or `-`
for stdin. `--tags` and `--staged-files` are repeatable for lists. `search` also
accepts `--fmt table` with `--keys title,collection,...` for a human-readable
listing; automation should keep the default JSON. Parse stdout as JSON even on
failure; do not scrape stderr.

## 3. What counts as a record

| Collection | Record file | Everything else |
| --- | --- | --- |
| `DOI` | `DOI/DOI-<doi with / as _>/<Journal>-<Author>-<YYYY-MM-DD>-<Short-Title>/<source>-glance.md` | `*-notes.md`, `skill/**`, `assets/**`, the PDF |
| `ISBN` | `ISBN/ISBN-<isbn>/<source>-glance.md` | chapter distillation, other Markdown, PDFs |
| `SelfHosted` | `SelfHosted/<UTC timestamp>/<source>-glance.md` | `assets/**`, other files |
| `Bilibili` / `YouTube` / `Vimeo` | `<Platform>/<video_id>/<author>_<YYYY-MM-DD>_<short title>/summary.md` | transcripts, `.seg/**`, assets |
| `Misc` | `Misc/<YYYYMMDDTHHMMSS.ffffffZ>/<topic>.md` | `assets/**` |

Rules that follow from this:

* One glance per version. A DOI bundle with two glances yields two versions; a
  bundle with none is still searchable from archived filenames with a warning.
* `*-notes.md` is a notes file, never a catalog record. A DOI bundle containing
  only notes produces no entry at all; notes are not returned by `search` and
  cannot be `edit`ed.
* Paths in arguments and results are Library-relative POSIX paths. Never pass an
  absolute path except in `--staged-files`.
* A bundle without a glance (`DOI`, `ISBN`, `SelfHosted`) is searchable from
  archived filenames and reports a warning; do not "fix" it unless asked.

## 4. Reading

### search

* At least one criterion is required. Dates are ISO and inclusive;
  `captured_from` must not be after `captured_to`. `tags` combine with AND.
  `collection` accepts one name or a comma-separated list (e.g. `DOI,ISBN`).
* `limit` is 1–100 (default 20); `offset` is non-negative.
* ISBN matching ignores hyphens and spaces; free `text` also matches stored
  identifiers such as ISBN.
* Results are grouped: each `works[]` entry has a `matched_version` (the record
  that matched) and a `versions[]` list. Each version carries `record_path`,
  `revision`, `bundle`, `collection`, `kind`, `attachments` and any `warnings`.
* Use the version's `record_path` for `attachments` and its `revision` for
  `edit`. Never hand-build a record path when a search result already has one.
* `--include-local-status` adds `local_content` (`present`/`missing`) for the
  returned page and asks git-annex; without git-annex the call fails with
  `annex_status_failed`. `--no-include-attachments` drops attachment lists.

### attachments

* Identify the bundle with `--path <record_path>` (a bundle path or entry id
  also works) or `--entry-id`.
* Returns every tracked attachment with `role`, `annex_tracked`, `size`, and
  `local_content`, plus a `summary` (`tracked`, `local_present`, `local_missing`)
  and a `missing` list.
* `local_content` comes from the index build unless `--refresh-local` is passed,
  which re-probes the filesystem; that needs git-annex.

### check

`check --path <relative path>` (omit for the whole checkout) returns `ok` and
`diagnostics[]` with `rule`, `severity`, `message` and `repair`, plus a `config`
object describing the rules in force. It is read-only; run it before and after a
write. It does not inspect uncommitted Git state or replace a diff review.

A Library may carry an optional `config.toml` at its root (see
`docs/CATALOG-CONFIG.md`). `check`, `save` and `edit` read it on every call:
it selects enabled collections, accepted bundle names, identifier formats and
extra required fields. Without it the built-in defaults apply.

## 5. Writing

### 5.1 `--request-id` is mandatory in practice

`writes.execute_write` rejects an empty request id with `invalid_argument`
(exit 1) even though the MCP schema marks `request_id` optional. **Always pass
`--request-id` on `save` and `edit`.** It must be 1–256 characters after
stripping.

* Choose one stable id per intended write. On a retry, reuse the same id **and
  the same metadata/staged files**.
* The same id with a different payload is a `conflict`
  (`request_id was already committed with a different payload`). A new intent
  needs a new id.
* One id covers one bundle/record write. Do not reuse an id across collections.

Result statuses:

| `status` | Meaning | What to do |
| --- | --- | --- |
| `committed` | New commit written and indexed. | Done. |
| `committed_index_pending` | Commit landed but the index refresh failed. | Retry the same id + payload; `index_error` explains. |
| `unchanged` | Nothing new; `commit_sha` is null. | Done; the record already exists. |
| `replayed: true` | This id already committed. | Treat as success; `commit_sha` is the original. |

The tool performs exactly one Git commit; do not stage, commit, merge or rebase
inside the Library yourself, and do not run a concurrent write against the same
checkout.

### 5.2 save: metadata contract

`--metadata` is a JSON object.

* `body` is **always required**, must be a non-empty Markdown string, and is
  written after the YAML frontmatter (never inside it).
* `collection` is the YAML-independent selector. It is **required for the video
  collections and for `SelfHosted`**. It may be omitted for `DOI` (inferred from
  `doi`), `ISBN` (from `isbn`) or `Misc` (from `body`).
* **Pass `SelfHosted` explicitly.** SelfHosted metadata has no identifier, so an
  omitted collection falls through to the `body` inference and archives the
  entry as `Misc`. A video save without `collection` fails rather than guessing.
* **Never pass `id`.** It is rejected with `invalid_argument`; the service
  allocates the `Misc`/`SelfHosted` UTC timestamp id and the bundle directory.

Required YAML on a write (`validate_metadata(..., writing=True)` is strict). The
table shows the built-in defaults; a `config.toml` may add required fields or
disable a collection, in which case `save`/`edit` fail with
`collection_disabled` or a validation diagnostic before committing:

| Collection | Required fields beyond `title` |
| --- | --- |
| all | `source`, `url`, `published`, `captured`, `tags` |
| `DOI` | `doi`, `authors`, `version_type` |
| `ISBN` | `isbn`, `authors`; `url` may be `""` |
| `Bilibili`/`YouTube`/`Vimeo` | `video_id`, `authors` |
| `SelfHosted` | (optional `authors`) |
| `Misc` | none — `id` is allocated, do not pass it |

* `stage` is added as `library`; do not set another value.
* `captured` must be exactly `YYYY-MM-DD` (a timestamp string is rejected).
* `published` is an ISO date, a zoned timestamp, or the literal `unknown`.
  `ISBN` also accepts `YYYY` and `YYYY-MM`.
* `tags` and `authors` must be non-empty lists of non-empty strings. `title`,
  `source` and `url` must be non-empty strings (except the ISBN empty `url`).
* `DOI` is normalised (`10.<registrant>/...`); the bundle is
  `DOI/DOI-<doi with "/" → "_">` (the arXiv prefix keeps `arXiv` casing).
* `ISBN` is checksum-validated, hyphens are preserved, and an existing canonical
  `ISBN-<isbn>` bundle with the same digits is reused. A stale bundle with an
  unverified suffix blocks the save with `conflict`.
* `video_id` may not contain `/`, `\`, NUL or whitespace; `published` must
  contain a `YYYY-MM-DD` date. One video id folder cannot be re-used under a
  different author/title folder.

Attachments (`--staged-files`, repeated):

* Each path must be absolute and point to a readable regular file; basenames
  must be unique and may not start with `.`.
* `*.md` (case-insensitive) is staged as a normal Git blob. **Every other
  extension goes to git-annex** (`git annex add --force-large`) — preflight
  git-annex first.
* Placement: `DOI`/`ISBN` at the bundle root; `Misc`, `SelfHosted` and videos
  under the bundle's `assets/`.
* An existing path is reused only when its content is byte-identical; otherwise
  `conflict`. A staged file named like the record, or like a `*-glance.md` beside
  the record, is a `conflict`.

There is **no dry-run flag**. To rehearse a save, point `--library` at a
disposable copy of the checkout (or a test fixture) and run the real command
there; validate afterwards with `check`. Never rehearse against the production
Library.

A save refuses to run unless the Library is the root of a Git checkout, and
stops on an in-progress merge/rebase/cherry-pick/revert, an unmerged index, or
local changes to the target paths (`conflict`).

If metadata fails validation the call exits 1 with code `validation_failed` and
`error.diagnostics[]` entries (`rule`, `severity`, `message`, `repair`). Fix the
metadata and retry; do not bypass the check.

### 5.3 edit

* `--path` must be the catalog record's `record_path` from `search`.
* `--revision` must be the exact 40-hex `revision` from that same search result
  (the Git blob SHA-1 of the record). A stale revision is a `conflict` and the
  error carries the current `revision`; re-search and retry with the new one.
* `--field-updates` is merged over the existing YAML; the Markdown body is left
  untouched.
* Identifiers are immutable: `doi`, `DOI`, `id`, `pmid`, `arxiv_id`, `video_id`,
  `isbn` are rejected with `invalid_argument`. Archive a new version/record
  instead.
* Only catalog records are editable; notes and other attachments are rejected.
* A no-op patch returns `unchanged`. After a successful edit, search again
  before editing the same record again.

## 6. Output, exit codes, errors

Every invocation prints one JSON document. Success payloads vary by command.
Failures look like:

```json
{"error": {"code": "conflict", "message": "...", "path": "...", "revision": "..."}}
```

Read `error.code`, not just the message.

| Exit | `error.code` | Meaning |
| --- | --- | --- |
| 0 | — | Success. |
| 1 | `invalid_argument` | Bad value in a valid invocation (missing body, missing request id, invalid DOI/ISBN/revision, immutable field, id passed). |
| 1 | `not_found` | No record for the path/entry id. |
| 1 | `conflict` | Stale revision, existing different record/attachment, id reused with another payload, dirty Git state. |
| 1 | `validation_failed` | Metadata violates a catalog rule; see `diagnostics`. |
| 1 | `collection_disabled` | The checkout's `config.toml` does not enable this collection. |
| 1 | `invalid_config` | `config.toml` is unreadable or invalid; report it, do not bypass the write. |
| 1 | `annex_status_failed` | git-annex query failed; check the preflight. |
| 1 | `git_failed` / `write_failed` / `recovery_required` | Git or filesystem failure. Stop, inspect, report; do not run destructive Git cleanup. |
| 2 | `usage` | Bad/missing flag, malformed JSON object, unreadable `@file`. Fix the invocation; retrying unchanged cannot help. |
| 2 | `config` | Library not found or index inside the checkout. Fix `--library`/`--index`. |

An unexpected exception is reported as code `error` with exit 1.

## 7. Minimal flow

```sh
LIB=/path/to/Library

annex-lib status --library "$LIB"
annex-lib search --library "$LIB" --title "conductive heme"
# take record_path and revision from a version in works[].versions[]

annex-lib attachments --library "$LIB" --path "<record_path>"

cat > /tmp/entry.json <<'JSON'
{
  "collection": "Misc",
  "title": "A topic note",
  "source": "internal-synthesis",
  "url": "https://example.org/note",
  "published": "2026-12-09",
  "captured": "2026-12-09",
  "tags": ["note"],
  "body": "# A topic note\n\nBody text.\n"
}
JSON

annex-lib save --library "$LIB" --metadata @/tmp/entry.json \
  --request-id misc-2026-12-09-1
annex-lib check --library "$LIB" --path "<bundle from the save result>"
```

For an edit:

```sh
annex-lib edit --library "$LIB" \
  --path "<record_path from search>" \
  --revision "<revision from the same search>" \
  --field-updates '{"tags":["note","reviewed"]}' \
  --request-id edit-2026-12-09-1
```

## 8. Where this skill lives

This file is `skills/annex-library/SKILL.md` in the Annex-Library repository.
How a client discovers and loads it is client-specific. For example, Hermes
documents project-level skills under `<repo>/.hermes/skills/` or
`<repo>/.agents/skills/` (the Git root), loaded only after `hermes skills trust`;
link or copy this directory there if that is your client. Do not assume automatic
discovery from `skills/`.
