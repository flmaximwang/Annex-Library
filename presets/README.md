# Catalog presets

One file per built-in collection, derived from `config.example.json` (`"schema": 2`):

| File | Explicit schema-2 settings | Enables |
| --- | --- | --- |
| `DOI.json` | `classification: "doi"`, `kind: "paper"`, `case_insensitive: true` | DOI papers (`DOI/DOI-<doi>/`) |
| `ISBN.json` | `classification: "isbn"`, `kind: "book"` | ISBN books (`ISBN/ISBN-<isbn>/`) |
| `Misc.json` | `auto_id: "utc_timestamp"`, `assets_dir: "assets"`, `kind: "misc-note"` | Misc notes (`Misc/<UTC timestamp>/`) |
| `SelfHosted.json` | `auto_id: "utc_timestamp"`, `assets_dir: "assets"`, `kind: "document"` | Self-hosted documents (`SelfHosted/<id>/`) |
| `Bilibili.json` | `assets_dir: "assets"`, `kind: "video-summary"` | Bilibili videos (`Bilibili/<video_id>/<author>_<published>_*/`) |
| `YouTube.json` | `assets_dir: "assets"`, `kind: "video-summary"` | YouTube videos (`YouTube/<video_id>/<author>_<published>_*/`) |
| `Vimeo.json` | `assets_dir: "assets"`, `kind: "video-summary"` | Vimeo videos (`Vimeo/<video_id>/<author>_<published>_*/`) |

Each file is a complete schema-2 `config.json`: it carries `"schema": 2`, the shared project-level `"format"` rules, and its single `"collections"` entry with the explicit schema-2 keys (`classification`, `auto_id`, `assets_dir`, `kind`, `case_insensitive`). Collection names that are not listed under `"collections"` are simply not configured. Copy a preset to the root of a Library for a single-collection checkout:

```sh
cp presets/DOI.json /path/to/Library/config.json
annex-lib check --library /path/to/Library
```

## Templates for custom collections

Because every preset is a complete, valid schema-2 config, it also serves as a template for a custom collection. In `config.json` you may use arbitrary safe directory names as collection names (for example `Cheatsheet` or `Ops`) and adjust the collection's `bundle`, `entry_id`, `auto_id`, `assets_dir`, `kind`, `required`, `format`, and other keys. See [`migration/config/1-to-2/README.md`](../migration/config/1-to-2/README.md#custom-collection-example) for a complete custom-collection example.

## Combining presets

To accept several collections, merge `"collections"` from the selected presets alongside `"schema": 2` and `"format"`, e.g. with `jq`:

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/DOI.json presets/Bilibili.json > /path/to/Library/config.json
```

For a checkout that accepts all seven built-in collections, copy `config.example.json` instead. `tests/test_presets.py` and `tests/test_migration_1_to_2.py` keep every preset in sync with `config.example.json`.

## Cheatsheet / ops manual bundle

[`presets/cheatsheet/`](cheatsheet/README.md) provides a ready-to-merge schema-2 preset bundle for operations and software manuals (`Software.json`, `Runbooks.json`, and `References.json`), validated by `tests/test_presets.py`.

## Catalog bundle

[`presets/catalog/`](catalog/README.md) provides a ready-to-merge schema-2 preset bundle for vendor, product, and service catalogs (`Vendors.json`, `Products.json`, and `Services.json`), validated by `tests/test_presets.py`.

## Roster bundle

[`presets/roster/`](roster/README.md) provides a ready-to-merge schema-2 preset bundle for people, institutions, and organizations (`People.json`, `Institutions.json`, and `Organizations.json`), validated by `tests/test_presets.py`.

## Diary preset

[`presets/diary/`](diary/README.md) provides a schema-2 preset for a date-and-topic diary checkout (`Diary/<year>/<month>/<day>/<topic>/` with Markdown descriptions in `summary.md` and attachments under `assets/`), validated by `tests/test_presets.py`.

See [`docs/CATALOG-CONFIG.md`](../docs/CATALOG-CONFIG.md) for the keys, format rules, templates, and error behavior, and [`migration/config/1-to-2/README.md`](../migration/config/1-to-2/README.md) when upgrading a schema-1 config.
