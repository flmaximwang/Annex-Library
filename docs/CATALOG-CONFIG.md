# Catalog configuration (`config.json`)

An Annex Library checkout can carry a `config.json` file at its root to control which collections are active, how metadata fields are validated, and how bundle directories and short entry IDs are constructed.

When `config.json` is absent, the service uses the built-in defaults in `annex_library/spec.py` (`DEFAULT_CONFIG`), which match `config.example.json`. When `config.json` is present but invalid or unreadable, the service fails loudly with an error (`SpecError` / `invalid_config`) and never silently falls back to defaults.

## Structure

```json
{
  "schema": 1,
  "format": {
    "doi": "^10\\.\\d{4,}/[^\\s/]+(?:/[^\\s/]+)*$",
    "isbn": "^(?:97[89][- ]?)?(?:\\d[- ]?){9}[\\dXx]$",
    "video_id": "^[^/\\\\\\s]+$",
    "stage": "^library$",
    "published": "YYYY-MM-dd",
    "captured": "YYYY-MM-dd"
  },
  "collections": {
    "DOI": {
      "bundle": "DOI-{doi}",
      "entry_id": "DOI-{doi}",
      "encode": { "doi": [["/", "_"], [":", "_"], ["<", "_"], [">", "_"]] },
      "required": ["doi", "title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"],
      "format": {
        "published": ["YYYY-MM-dd", "^\\d{4}-\\d{2}$", "^\\d{4}$", "^unknown$"]
      }
    }
  }
}
```

### Top-level keys

| Key | Required | Description |
| --- | --- | --- |
| `schema` | Yes | Must be integer `1`. |
| `format` | No | Project-level map of field name → format rule (pattern string or array of pattern strings). |
| `collections` | No | Map of enabled collection name → collection rules. Known collections: `DOI`, `ISBN`, `Misc`, `SelfHosted`, `Bilibili`, `YouTube`, `Vimeo`. Any collection omitted here is disabled (`collection.disabled`). |

### Format rules (`format`)

Each value under top-level `format` or collection-level `collections.<Name>.format` is either:

- A **single format string**, or
- A **non-empty array of format strings** (valid if *any* element matches).

Each pattern string is one of:

1. `"YYYY-MM-dd"` — strict real-calendar ISO date (`2026-02-30` is rejected).
2. Any other string — compiled as a Python regular expression and checked with `re.fullmatch` against string field values.

Collection-level `format` entries **override** top-level `format` entries of the same field name (for example, `Bilibili` and `YouTube` override `published` and `captured` to allow zoned ISO-8601 timestamps alongside `YYYY-MM-dd`, while `DOI` allows `YYYY-MM` and `YYYY` publication dates).

Built-in structural checks (such as ISBN-10/ISBN-13 check digits and cross-bundle ISBN/identifier collisions) continue to run in Python code in addition to config-declared format rules.

### Collection keys (`collections.<Name>`)

| Key | Required | Description |
| --- | --- | --- |
| `bundle` | Yes | Path template relative to `<Collection>/` for a bundle directory (e.g. `DOI-{doi}`, `{video_id}/{author}_{published}_*`). May include `/` for multi-level bundles and a `*` wildcard in a segment. |
| `entry_id` | Yes | Single-segment short identifier template for every record in the collection (e.g. `DOI-{doi}`, `ISBN-{isbn}`, `{id}`, `{video_id}`). Must not contain `/` or `*`. |
| `encode` | No | Map of field name → `[old, new]` pair (or array of `[old, new]` pairs) applied sequentially **only** when rendering `bundle` and `entry_id` templates (never mutating `metadata.json`). |
| `required` | No | Array of required field names in `metadata.json`. |
| `format` | No | Collection-specific format overrides merged on top of project-level `format`. |

### Template placeholders

- `{field}` resolves `metadata[field]` as a string, then applies `encode[field]` if configured.
- `{author}` resolves `metadata["author"]` if present, otherwise `metadata["authors"][0]` (with `/` replaced by `_`).
- `{published}` resolves the `YYYY-MM-DD` leading date of `metadata["published"]` when it begins with an ISO date (so `2026-11-05T18:25+08:00` renders as `2026-11-05`), or the raw string otherwise (so `Vimeo`'s `encode: {"published": ["unknown", "NA"]}` maps `"unknown"` to `"NA"`).
- `*` matches one or more non-`/` characters in that path segment during `check`, and is filled with a title slug during `save`.

## Fixed bundle layout (non-configurable)

Every bundle in every enabled collection uses a fixed pair of files:

- `metadata.json` — canonical metadata JSON object, plus optional `"sources"` mapping holding raw upstream payloads (e.g. `crossref`, `openlibrary`, `pdf`).
- `summary.md` — pure Markdown notes/summary (no YAML frontmatter). Created empty by `save` when `body` is omitted or blank; required alongside `metadata.json` by `check`.

Because `metadata.json` + `summary.md` is fixed across all collections, filenames inside a bundle are never configurable.
