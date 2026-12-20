# Benchbook Presets

Schema-2 presets for a physical device, lab instrument & benchtop equipment operation Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Devices.json` | `Devices` | `Devices/<device>/<topic>/` | `DEV-{device}_{topic}` | `device-guide` |
| `Consumables.json` | `Consumables` | `Consumables/<item>/<topic>/` | `CON-{item}_{topic}` | `consumable-guide` |
| `Runbooks.json` | `Runbooks` | `Runbooks/<id>/` | `RB-{id}` | `runbook` |
| `References.json` | `References` | `References/<id>/` | `REF-{id}` | `reference` |

All `id` / `device` / `item` / `topic` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `type`, `vendor`, `model`, `location`, `catalog_id`, `verified`, `aliases`, `source`, and `sources`.

## Scope

Benchbook holds operational manuals, startup/shutdown SOPs, maintenance, calibration, booking workflows, and hardware compatibility notes for physical instruments, lab equipment, probes, and hardware peripherals. Software/CLI/server operations stay in `Cheatsheet`, while vendor/product/procurement specs stay in `Catalog`.
