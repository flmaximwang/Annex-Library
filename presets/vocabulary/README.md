# Vocabulary Library Presets

Schema-2 presets for a multilingual vocabulary Annex Library organized by language:

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `English.json` | `English` | `English/<id>/` | `EN-<id>` | `slug` → `id` (`allow_explicit: true`) | `vocabulary` |
| `Chinese.json` | `Chinese` | `Chinese/<id>/` | `ZH-<id>` | `slug` → `id` (`allow_explicit: true`) | `vocabulary` |
| `Japanese.json` | `Japanese` | `Japanese/<id>/` | `JA-<id>` | `slug` → `id` (`allow_explicit: true`) | `vocabulary` |
| `Other.json` | `Other` | `Other/<id>/` | `OTH-<id>` | `slug` → `id` (`allow_explicit: true`) | `vocabulary` |
| `Etymology.json` | `Etymology` | `Etymology/<id>/` | `ETY-<id>` | `slug` → `id` (`allow_explicit: true`) | `etymology` |

All four presets share the same top-level `"format"` rules:

- `id`: ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`).
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `type` (optional): `word | phrase | idiom | root | affix | etymology | thesaurus | concept | reference`.
- `language` (optional): lowercase ISO 639-1/2/3 tag (e.g. `en`, `zh`, `ja`, `la`, `grc`, `pie`, `fr`, `de`).
- `captured`, `verified` (optional): `YYYY-MM-dd`.

> Note: Adding another language later is just adding a new collection file/block with its own `entry_id` prefix (e.g., `FR-{id}` for `French`), or saving into `Other/` with `language` set. When saving entries with non-ASCII titles, pass an explicit ASCII kebab-case `id`.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/vocabulary/*.json > config.json
```
