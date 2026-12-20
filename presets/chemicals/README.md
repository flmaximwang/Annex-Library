# Chemicals Presets

Schema-2 presets for a concrete chemical substances & reactions Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Substances.json` | `Substances` | `Substances/<id>/` | `SUB-<id>` | `substance` |
| `Reactions.json` | `Reactions` | `Reactions/<id>/` | `RXN-<id>` | `reaction` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `formula`, `cas`, `smiles`, `inchi_key`, `molecular_weight`, `category`, `aliases`, `hazard`, `source`, and `sources`.

## Scope

Only concrete chemical substances (elements, compounds, ions, solvents, buffers, polymers, antibiotics, dyes, small-molecule cofactors, catalysts, gases, mixtures) and concrete chemical reactions belong here. Biological parts/enzymes/receptors and general chemistry textbook concepts (functional groups, broad classes, reaction theory) stay outside this library (e.g. in `Wiki`).
