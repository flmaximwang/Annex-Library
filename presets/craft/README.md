# Craft Presets

Schema-2 presets for a real-world practical craft, experimental protocol, recipe, and technique Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Protocols.json` | `Protocols` | `Protocols/<id>/` | `PRO-{id}` | `protocol` |
| `Recipes.json` | `Recipes` | `Recipes/<id>/` | `RCP-{id}` | `recipe` |
| `Techniques.json` | `Techniques` | `Techniques/<id>/` | `TEC-{id}` | `technique` |
| `References.json` | `References` | `References/<id>/` | `REF-{id}` | `reference` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Domains are expressed via tags (e.g. `craft/life-science`, `craft/chemistry`, `craft/materials`, `craft/electronics`, `craft/culinary`, `craft/art`, `craft/everyday`).

Optional `metadata.json` fields include `validation` (`documented` / `reproduced` / `adapted` / `deprecated`), `verified` (`YYYY-MM-dd`), `version`, `duration`, `yield`, `hazard`, `aliases`, `devices`, `chemicals`, `biota`, `catalog_ids`, `source`, and `sources`.

## Scope

Craft stores actionable real-world procedures, formulations/recipes, hands-on techniques, and practical bench reference tables. Software/CLI/server operations stay in `Cheatsheet`, physical device/instrument/labware manuals stay in `Benchbook`, and conceptual/theoretical knowledge stays in `Wiki`.
