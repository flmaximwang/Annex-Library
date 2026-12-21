# Catalog configuration (`config.json`)

An Annex Library checkout **must** carry a `config.json` file at its root. Schema 2 defines the complete catalog contract: which collections exist, how metadata fields are validated, how bundle directories and short entry IDs are constructed, which classification handler runs, how auto-IDs are allocated, where attachments live, and which `kind` is recorded.

A checkout without `config.json`, or with an unreadable, malformed, or invalid one, fails loudly with `SpecError` / `invalid_config`. There is no built-in default configuration and no `DEFAULT_CONFIG` fallback. Create a config from `config.example.json` or a file under `presets/`, or migrate an existing schema-1 config with [`migration/config/1-to-2/`](../migration/config/1-to-2/README.md).

## Schema 2 contract

- `config.json` is mandatory at the Library checkout root for every command and tool.
- `schema` must be the integer `2`. `schema: 1` is rejected loudly with an unsupported-schema error that points to the 1-to-2 migration; there is no runtime compatibility layer or silent upgrade.
- Unknown top-level keys and unknown collection keys are rejected. Invalid values (wrong JSON types, unsafe paths/templates, duplicate case-folded collection names, unknown classifications, bad format patterns) are rejected at parse time.
- Optional collection keys accept explicit `null` as "unset" (`case_insensitive: null` means `false`).
- Only collections listed under `collections` are enabled. Top-level directories for unconfigured collections are ignored by catalog scanning and `check`; targeting an unconfigured collection in a write/edit fails with `collection_disabled`.
- Start from `config.example.json` or `presets/<Collection>.json`; the migration for schema 1 is `migration/config/1-to-2/migrate.py` (see [Migration from schema 1](#migration-from-schema-1)).

## Structure

```json
{
  "schema": 2,
  "format": {
    "doi": "^10\\.\\d{4,}/[^\\s/]+(?:/[^\\s/]+)*$",
    "stage": "^library$",
    "published": "YYYY-MM-dd",
    "captured": "YYYY-MM-dd"
  },
  "collections": {
    "DOI": {
      "bundle": "DOI-{doi}",
      "entry_id": "DOI-{doi}",
      "classification": "doi",
      "kind": "paper",
      "case_insensitive": true,
      "encode": { "doi": [["/", "_"], [":", "_"], ["<", "_"], [">", "_"]] },
      "required": ["doi", "title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"],
      "format": {
        "published": ["YYYY-MM-dd", "^\\d{4}-(?:0[1-9]|1[0-2])$", "^\\d{4}$", "^unknown$"]
      }
    },
    "Ops": {
      "bundle": "{id}",
      "entry_id": "{id}",
      "auto_id": { "template": "{YYYY-MM-DD}-{seq:3}", "allow_explicit": false },
      "assets_dir": "assets",
      "kind": "ops-note",
      "required": ["id", "title", "captured", "stage", "tags"],
      "format": { "id": "^\\d{4}-\\d{2}-\\d{2}-\\d{3}$" }
    }
  }
}
```

### Top-level keys

| Key | Required | Description |
| --- | --- | --- |
| `schema` | Yes | Must be the integer `2`. |
| `format` | No | Project-level map of field name → format rule (pattern string or array of pattern strings). |
| `collections` | No | Map of enabled collection name → collection rules. Defaults to `{}` (no collections). |

### Collection names

Collection names are not restricted to a built-in whitelist. Any safe single-segment directory name is accepted (`DOI`, `ISBN`, `Misc`, `Cheatsheet`, `Ops`, `Papers`, …), subject to these rules:

- Nonempty string with no leading or trailing whitespace.
- Must be one path segment: no `/`, `\`, or NUL characters.
- Must not be `.` or `..`, must not start with `.`, and must not be `config.json`.
- Names must be unique **case-insensitively**: a config declaring both `Ops` and `ops` (or `DOI` and `doi`) is rejected as a duplicate-name collision.

A directory that is not named in `collections` is not a catalog collection. `check` ignores it quietly, the scanner/index never indexes it, and write/edit requests targeting it fail with `collection_disabled`.

### Format rules (`format`)

Each value under top-level `format` or collection-level `collections.<Name>.format` is either:

- A **single nonempty format string**, or
- A **nonempty array of nonempty format strings** (valid if *any* element matches).

Each pattern string is one of:

1. `"YYYY-MM-dd"` — strict real-calendar ISO date (`2026-02-30` is rejected).
2. Any other string — compiled as a Python regular expression and checked with `re.fullmatch` against string field values.

Collection-level `format` entries **override** top-level `format` entries of the same field name (for example, `Bilibili` and `YouTube` override `published` and `captured` to allow zoned ISO-8601 timestamps alongside `YYYY-MM-DD`, while `DOI` allows `YYYY-MM` and `YYYY` publication dates).

Empty patterns and invalid regular expressions are configuration errors. Built-in structural checks (such as ISBN-10/ISBN-13 check digits and cross-bundle ISBN/identifier collisions) continue to run through the collection's classification handler in addition to config-declared format rules.

### Collection keys (`collections.<Name>`)

| Key | Required | Description |
| --- | --- | --- |
| `bundle` | Yes | Path template relative to `<Collection>/` for a bundle directory (e.g. `DOI-{doi}`, `{video_id}/{author}_{published}_*`). May include `/` for multi-level bundles and a `*` wildcard in a segment. |
| `entry_id` | Yes | Single-segment short identifier template for every record in the collection (e.g. `DOI-{doi}`, `ISBN-{isbn}`, `{id}`, `{video_id}`). Must not contain `/` or `*`. |
| `encode` | No | Map of field name → `[old, new]` pair (or array of `[old, new]` pairs) applied sequentially **only** when rendering `bundle` and `entry_id` templates (never mutating `metadata.json`). |
| `required` | No | Array of required field names in `metadata.json`. |
| `format` | No | Collection-specific format overrides merged on top of project-level `format`. |
| `classification` | No | Classification handler name: `"doi"` or `"isbn"`. Omitted means the base handler. See [Classification](#classification). |
| `auto_id` | No | Automatic ID allocation rule (string shorthand or object). Omitted means the caller supplies the ID field. See [`auto_id` reference](#auto_id-reference). |
| `assets_dir` | No | Bundle-relative directory for staged attachments (e.g. `"assets"` or `"assets/figures"`). Omitted/empty/`null` places attachments at the bundle root. See [`assets_dir`](#assets_dir). |
| `kind` | No | Nonempty kind label recorded for records in this collection (for example `"paper"`, `"book"`, `"misc-note"`, `"video-summary"`). |
| `case_insensitive` | No | Boolean, default `false`. When `true`, bundle-template validation and single-segment bundle reuse match case-insensitively, and identifier-collision checks fold case. |

### Classification

`classification` selects a pluggable handler from `src/annex_library/classifications/` (base, `doi`, `isbn`). Unknown names are rejected; omitting the key uses the base handler, which adds no identifier-specific behavior.

- `"doi"`: normalizes/validates DOIs on save, skips `*-notes.md` files during catalog scanning, reuses existing case-insensitive DOI bundle directories, and enables Crossref enrichment for incomplete bibliography metadata.
- `"isbn"`: validates ISBN-10/ISBN-13 check digits, canonicalizes hyphenated ISBNs for bundle reuse/collision checks, and enables OpenLibrary enrichment.

### `auto_id` reference

`auto_id` describes how the service generates an entry ID when the caller omits the configured ID field on `save`. The generated field defaults to the first placeholder of the collection's `entry_id` template.

The value is either a **string shorthand** (template with default field, `allow_explicit: true`, `timezone: "utc"`) or an **object** placed under the `auto_id` key:

```json
{
  "template": "{YYYY-MM-DD}-{seq:3}",
  "field": "id",
  "allow_explicit": true,
  "timezone": "utc"
}
```

Object keys:

| Key | Required | Description |
| --- | --- | --- |
| `template` | Yes | Nonempty auto-ID template (details below). Must not contain `/`, `\`, NUL, or whitespace, and must not be `.` or `..`. |
| `field` | No | Metadata field to allocate; must be a valid identifier (`^[A-Za-z_][A-Za-z0-9_]*$`). Defaults to the first `entry_id` placeholder, so a shorthand config needs an `entry_id` like `{id}` or `Paper-{doi}`. |
| `allow_explicit` | No | Boolean, default `true`. When `true`, callers may pass the ID field explicitly (still subject to format validation). When `false`, passing the ID field on `save` fails with `invalid_argument`. |
| `timezone` | No | `"utc"` (default) or `"local"`. Affects date/time tokens and local-time presets; UTC-only presets (`utc_timestamp`, `iso_timestamp`, `unix_ms`, `unix_s`, `uuid7`, `ulid`) always render in UTC. |

Unknown object keys are rejected. Template forms:

- **Named presets** (bare string): `utc_timestamp` (`YYYYMMDDTHHMMSS.ffffffZ`), `iso_timestamp` (`YYYY-MM-DDTHH-mm-ssZ`), `uuid4` (canonical UUID-4), `uuid4_hex` (32 lowercase hex), `uuid7` (time-ordered UUID-7), `ulid` (26-character ULID), `unix_ms`, `unix_s`, `slug` (ASCII kebab-case title slug, max 60 chars, `untitled` fallback; non-ASCII titles fall back to a deterministic `item-<hash>`, or `<ascii-prefix>-<hash>` when ASCII words are present).
- **Bare date/time templates**: date/time tokens `YYYY`, `YY`, `MM`, `DD`/`dd`, `HH`, `mm`, `ss`, `SSS` (milliseconds), `ffffff` (microseconds), plus literal `-`, `_`, `.`, digits, `T`, `Z`. A bare template must contain at least one date/time token (examples: `YYYY-MM-DD`, `YYYYMMDD_HHmmss`, `YYYY-MM-DD_HH-mm-ss`).
- **Braced composable templates**:
  - Date/time tokens: `{YYYY}`, `{YY}`, `{MM}`, `{DD}`, `{dd}`, `{HH}`, `{mm}`, `{ss}`, `{SSS}`, `{ffffff}`; combined tokens `{YYYY-MM-DD}`, `{YYYY-MM-dd}`, `{YYYYMMDD}`, `{YYYY-MM}`, `{HHmmss}`.
  - Presets inside braces: `{utc_timestamp}`, `{iso_timestamp}`, `{unix_ms}`, `{unix_s}`, `{uuid4}`, `{uuid7}`, `{ulid}`, `{slug}`, `{seq}`.
  - Parameterized tokens `{name:width}` (positive integer width): `uuid4` (≤32), `uuid7` (≤32), `hex` (≤64), `rand` (≤64), `alnum` (≤64), `slug` (≤120), `seq` (≤12). For example `{uuid4:8}`, `{slug:20}`, `{hex:12}`, `{seq:3}`. Slug output is always ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`); non-ASCII word characters that do not fold to ASCII are replaced with an 8-character SHA-256 suffix, and truncation keeps `{slug:width}` within its width.
  - Metadata field tokens such as `{software}` or `{title}` resolve a nonempty scalar metadata field (applying any configured `encode` mapping for that field).
  - At most one `{seq}`/`{seq:N}` token is allowed per template. Without a width the sequence is unpadded; with `{seq:N}` it is zero-padded to `N` digits. The next number is one more than the highest matching existing ID in the collection (bundle directory names and stored ID fields).

Examples: `utc_timestamp`, `YYYY-MM-DD`, `{YYYY-MM-DD}-{seq:3}`, `{software}-{slug:20}`, `{slug}`, and `{"template": "iso_timestamp", "field": "id", "allow_explicit": false}`.

### `assets_dir`

`assets_dir` is an optional bundle-relative directory for staged attachments:

- It must be a relative path of safe path segments: no leading or trailing `/`, no backslash, NUL, surrounding whitespace, empty segments, `.` or `..` segments.
- `null` or `""` means "unset": attachments are placed directly inside the bundle directory (for example `DOI/DOI-…/paper.pdf`).
- `"assets"` places attachments under `<bundle>/assets/…`; multi-segment values such as `"assets/figures"` are allowed.

### `kind`

`kind` is an optional nonempty string (leading/trailing whitespace is trimmed). When set, the index and search results report it as `version.kind` and index filtering can use it; when omitted, `kind` is stored as `null`. It is descriptive metadata for consumers, not a validation rule.

### `case_insensitive`

`case_insensitive` is an optional boolean (default `false`). When `true`:

- `bundle` template validation matches folder names case-insensitively (`DOI-10.1002_smll...` and `doi-10.1002_SMLL...` both match).
- Single-segment base collections reuse an existing bundle directory whose name matches the rendered bundle case-insensitively.
- Identifier-collision checks compare rendered IDs case-insensitively.

### Template placeholders

- `{field}` resolves `metadata[field]` as a string, then applies `encode[field]` if configured.
- `{author}` resolves `metadata["author"]` if present, otherwise `metadata["authors"][0]` (with `/` replaced by `_`).
- `{published}` resolves the `YYYY-MM-DD` leading date of `metadata["published"]` when it begins with an ISO date (so `2026-11-05T18:25+08:00` renders as `2026-11-05`), or the raw string otherwise (so `Vimeo`'s `encode: {"published": ["unknown", "NA"]}` maps `"unknown"` to `"NA"`).
- `*` matches one or more non-`/` characters in that path segment during `check`, and is filled with a title slug during `save`.
- Rendered template segments must be nonempty, must not be `.` or `..`, and must not contain `/`, `\`, or NUL; unsafe rendered values fail the write.

## Fixed bundle layout (non-configurable)

Every bundle in every enabled collection uses a fixed pair of files:

- `metadata.json` — canonical metadata JSON object, plus optional `"sources"` mapping holding raw upstream payloads (e.g. `crossref`, `openlibrary`, `pdf`).
- `summary.md` — pure Markdown notes/summary (no YAML frontmatter). Created empty by `save` when `body` is omitted or blank; required alongside `metadata.json` by `check`.

Because `metadata.json` + `summary.md` is fixed across all collections, filenames inside a bundle are never configurable.

## Migration from schema 1

Schema 1 configs are not accepted at runtime. Upgrade them with the standalone script in [`migration/config/1-to-2/`](../migration/config/1-to-2/README.md) (Python 3.11+, standard library only):

```sh
./migration/config/1-to-2/migrate.py /path/to/Library --dry-run   # review unified diff
./migration/config/1-to-2/migrate.py /path/to/Library             # write in place
```

The script sets `"schema": 2` and adds the explicit schema-2 keys for the built-in collection names while preserving templates, formats, required fields, unknown keys, and custom collections. It writes in place by default; `--dry-run` prints a unified diff, and `--output OTHER.json` writes a review copy elsewhere. `config.example.json` and `presets/*.json` are ready-made schema-2 starting points.
