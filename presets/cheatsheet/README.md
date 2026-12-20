# Cheatsheet / Ops Manual Presets

Schema-2 presets for an operations & software manual Annex Library (usage guides, cheatsheets, cross-tool runbooks, and archived external references):

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `Software.json` | `Software` | `Software/<software>/<topic>/` | `SW-<software>_<topic>` | `slug` → `topic` (`allow_explicit: true`) | `software-guide` |
| `Runbooks.json` | `Runbooks` | `Runbooks/<id>/` | `RB-<id>` | `slug` → `id` | `runbook` |
| `References.json` | `References` | `References/<id>/` | `REF-<id>` | `utc_timestamp` → `id` (explicit slug also allowed) | `reference` |

All three presets share the same top-level `"format"` rules:

- `id`, `software`, `topic`: ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`); `References` also allows UTC timestamps (`YYYYMMDDTHHMMSS.ffffffZ`).
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `type` (optional): `cheatsheet | guide | runbook | troubleshoot | config | reference`.
- `captured`, `published`, `verified` (optional): `YYYY-MM-dd` (`References.published` also accepts `YYYY-MM`, `YYYY`, or `unknown`).

> Note: When saving records with non-ASCII (e.g. Chinese) titles into `Software` or `Runbooks`, pass an explicit ASCII kebab-case `topic` / `id` so it satisfies the slug format rule.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/cheatsheet/Software.json presets/cheatsheet/Runbooks.json presets/cheatsheet/References.json \
  > /path/to/Cheatsheet/config.json
```
