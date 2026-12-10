# Catalog presets

One file per collection, copied from `config.example.toml`:

| File | Enables |
| --- | --- |
| `DOI.toml` | DOI papers (`DOI-`, `PMID-`, `arXiv-` bundles) |
| `ISBN.toml` | ISBN books |
| `Misc.toml` | Misc notes |
| `SelfHosted.toml` | Self-hosted documents |
| `Bilibili.toml` | Bilibili videos |
| `YouTube.toml` | YouTube videos |
| `Vimeo.toml` | Vimeo videos |

Each file is a complete `config.toml`: it has its own `schema = 1`, enables its
collection and therefore disables every other one. Copy it to the root of a
Library for a single-format checkout:

```sh
cp presets/DOI.toml /path/to/Library/config.toml
annex-lib check --library /path/to/Library
```

## Combining presets

To accept several collections, keep a single `schema = 1` line and append the
`[collections.*]` tables. For example, DOI papers plus Bilibili videos:

```sh
{
  printf 'schema = 1\n'
  for preset in DOI Bilibili; do
    sed '/^schema = 1$/d' "presets/$preset.toml"
  done
} > /path/to/Library/config.toml
```

The comments from each preset are kept; duplicate `schema` keys are removed.
For a checkout that accepts all seven collections, copy `config.example.toml`
instead. `tests/test_presets.py` keeps every preset in sync with the example.

See [`docs/CATALOG-CONFIG.md`](../docs/CATALOG-CONFIG.md) for the keys, formats
and error behavior.
