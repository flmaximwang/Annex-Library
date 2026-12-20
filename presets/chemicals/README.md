# Chemicals Presets

Schema-2 presets for a chemical substances, compound families, functional groups & reactions Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Substances.json` | `Substances` | `Substances/<id>/` | `SUB-<id>` | `substance` |
| `Families.json` | `Families` | `Families/<id>/` | `FAM-<id>` | `family` |
| `Functionals.json` | `Functionals` | `Functionals/<id>/` | `FNG-<id>` | `functional` |
| `Reactions.json` | `Reactions` | `Reactions/<id>/` | `RXN-<id>` | `reaction` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `formula`, `cas`, `smiles`, `smarts`, `inchi_key`, `molecular_weight`, `category`, `family_type`, `group_type`, `aliases`, `hazard`, `source`, and `sources`.

## Scope

Concrete chemical substances (`Substances`), compound families / structural scaffolds (`Families`, e.g., porphyrins, metalloporphyrins, steroids, sterols, phosphoglycerides, cyanines), functional groups / chemical moieties (`Functionals`), and concrete chemical reactions (`Reactions`) belong here. Biological parts/enzymes/receptors and general chemistry textbook theory or instruments stay outside this library (e.g. in `Wiki`).
