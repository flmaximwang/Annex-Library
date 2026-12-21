# Roster Presets (People, Institutions & Organizations)

Schema-2 presets for a people, institutions, and organizations Annex Library (`Roster`):

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `People.json` | `People` | `People/<id>/` | `PER-<id>` | `slug` → `id` (`allow_explicit: true`) | `person` |
| `Institutions.json` | `Institutions` | `Institutions/<id>/` | `INST-<id>` | `slug` → `id` (`allow_explicit: true`) | `institution` |
| `Organizations.json` | `Organizations` | `Organizations/<id>/` | `ORG-<id>` | `slug` → `id` (`allow_explicit: true`) | `organization` |

Shared top-level `"format"` rules:

- `id`: ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). `slug` generates ASCII kebab-case automatically for Chinese/non-ASCII names (falling back to a deterministic `item-<hash>` or `<ascii-prefix>-<hash>`); an explicit ASCII kebab-case slug may still be passed.
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `type` (optional): `person | university | institute | repository | database | society | association | company | group | other`.
- `captured`, `verified` (optional): `YYYY-MM-dd`.

Use hierarchical tags (e.g. `institution/<slug>`, `org/<slug>`, `field/<topic>`, `role/<role>`) to link people with their affiliations.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/roster/People.json presets/roster/Institutions.json presets/roster/Organizations.json \
  > /path/to/Roster/config.json
```
