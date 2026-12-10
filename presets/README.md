# Catalog presets

One file per collection, derived from `config.example.json`:

| File | Enables |
| --- | --- |
| `DOI.json` | DOI papers (`DOI/DOI-<doi>/`) |
| `ISBN.json` | ISBN books (`ISBN/ISBN-<isbn>/`) |
| `Misc.json` | Misc notes (`Misc/<UTC timestamp>/`) |
| `SelfHosted.json` | Self-hosted documents (`SelfHosted/<id>/`) |
| `Bilibili.json` | Bilibili videos (`Bilibili/<video_id>/<author>_<published>_*/`) |
| `YouTube.json` | YouTube videos (`YouTube/<video_id>/<author>_<published>_*/`) |
| `Vimeo.json` | Vimeo videos (`Vimeo/<video_id>/<author>_<published>_*/`) |

Each file is a complete `config.json`: it carries `"schema": 1`, the shared project-level `"format"` rules, and its single `"collections"` entry (so every other collection is disabled). Copy it to the root of a Library for a single-collection checkout:

```sh
cp presets/DOI.json /path/to/Library/config.json
annex-lib check --library /path/to/Library
```

## Combining presets

To accept several collections, merge `"collections"` from the selected presets alongside `"schema": 1` and `"format"`, e.g. with `jq`:

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/DOI.json presets/Bilibili.json > /path/to/Library/config.json
```

For a checkout that accepts all seven collections, copy `config.example.json` instead. `tests/test_presets.py` keeps every preset in sync with `config.example.json`.

See [`docs/CATALOG-CONFIG.md`](../docs/CATALOG-CONFIG.md) for the keys, format rules, templates, and error behavior.
