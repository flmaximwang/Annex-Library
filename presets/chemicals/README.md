# Chemicals Presets

Schema-2 presets for a chemical substances, functional groups & reactions Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Substances.json` | `Substances` | `Substances/<id>/` | `SUB-<id>` | `substance` |
| `Functionals.json` | `Functionals` | `Functionals/<id>/` | `FNG-<id>` | `functional` |
| `Reactions.json` | `Reactions` | `Reactions/<id>/` | `RXN-<id>` | `reaction` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `formula`, `cas`, `smiles`, `smarts`, `inchi_key`, `molecular_weight`, `category`, `group_type`, `aliases`, `hazard`, `source`, and `sources`.

## Scope

Concrete chemical substances (elements, compounds, ions, solvents, buffers, polymers, antibiotics, dyes, small-molecule cofactors, catalysts, gases, mixtures), functional groups / chemical moieties (`Functionals`), and concrete chemical reactions belong here. Biological parts/enzymes/receptors and general chemistry textbook concepts (broad compound classes, coordination/reaction theory, instruments) stay outside this library (e.g. in `Wiki`).
