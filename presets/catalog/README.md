# Catalog Presets (Vendors, Products & Services)

Schema-2 presets for a vendor, product, and service catalog Annex Library (replacing alphabetical `A/`–`Z/` folders with structured `Vendors` / `Products` / `Services` collections):

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `Vendors.json` | `Vendors` | `Vendors/<vendor>/` | `V-<vendor>` | `slug` → `vendor` (`allow_explicit: true`) | `vendor` |
| `Products.json` | `Products` | `Products/<vendor>/<id>/` | `P-<vendor>_<id>` | `slug` → `id` (`allow_explicit: true`) | `product` |
| `Services.json` | `Services` | `Services/<vendor>/<id>/` | `S-<vendor>_<id>` | `slug` → `id` (`allow_explicit: true`) | `service` |

Shared top-level `"format"` rules:

- `vendor`, `id`: ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). `slug` generates ASCII kebab-case automatically: Chinese/non-ASCII titles fall back to a deterministic `item-<hash>` (or `<ascii-prefix>-<hash>` when the title also has ASCII words), and an explicit ASCII kebab-case slug may still be passed.
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `category` (optional): `reagent | consumable | instrument | equipment | software | cloud | service | hardware | electronics | other`.
- `captured`, `verified` (optional), `quoted` (optional quote date): `YYYY-MM-dd`.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/catalog/Vendors.json presets/catalog/Products.json presets/catalog/Services.json \
  > /path/to/Catalog/config.json
```
