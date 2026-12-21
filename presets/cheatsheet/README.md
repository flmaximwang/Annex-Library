# Cheatsheet / Ops Manual Presets

Schema-2 presets for an operations & software manual Annex Library (usage guides, cheatsheets, cross-tool runbooks, and archived external references):

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `Software.json` | `Software` | `Software/<software>/<topic>/` | `SW-<software>_<topic>` | `slug` → `topic` (`allow_explicit: true`) | `software-guide` |
| `Hosts.json` | `Hosts` | `Hosts/<host>/<topic>/` | `HOST-<host>_<topic>` | `slug` → `topic` (`allow_explicit: true`) | `host-status` |
| `Runbooks.json` | `Runbooks` | `Runbooks/<id>/` | `RB-<id>` | `slug` → `id` | `runbook` |
| `References.json` | `References` | `References/<id>/` | `REF-<id>` | `utc_timestamp` → `id` (explicit slug also allowed) | `reference` |

All four presets share the same top-level `"format"` rules:

- `id`, `software`, `host`, `topic`: ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`); `References` also allows UTC timestamps (`YYYYMMDDTHHMMSS.ffffffZ`).
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `type` (optional): `cheatsheet | guide | runbook | troubleshoot | config | reference | status | inventory`.
- `captured`, `published`, `verified` (optional): `YYYY-MM-dd` (`References.published` also accepts `YYYY-MM`, `YYYY`, or `unknown`). For `Hosts`, keep only quasi-static host baseline state (hardware, service/port table, paths, known constraints) — not real-time monitoring or secrets — and maintain `verified` whenever re-checked.

> Note: `slug` always generates ASCII kebab-case `topic` / `id`, including for non-ASCII (e.g. Chinese) titles: pure non-ASCII titles become a deterministic `item-<hash>`, and mixed ASCII/non-ASCII titles become `<ascii-prefix>-<hash>`. An explicit ASCII kebab-case `topic` / `id` may still be passed.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/cheatsheet/Software.json presets/cheatsheet/Hosts.json presets/cheatsheet/Runbooks.json presets/cheatsheet/References.json \
  > /path/to/Cheatsheet/config.json
```
