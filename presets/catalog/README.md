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
- `captured`, `verified` (optional), `quoted` (optional quote date), `valid_until` (optional quote validity date): `YYYY-MM-dd`.

## Standard `quotes` structure

Procurement records store quotes in a single optional top-level `quotes` array in `metadata.json` (validated whenever `"quotes"` is present, on any collection). Every quote object has the same shape, so prices, pack sizes, tax treatment, dates, and provenance stay machine-readable instead of using ad-hoc field names.

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `currency` | yes | string | ISO 4217 uppercase 3-letter code (`^[A-Z]{3}$`), e.g. `CNY`, `USD`, `EUR`, `JPY`, `GBP`. |
| `unit_price` | yes | number | Non-negative finite price per unit (`int` or `float`, never a boolean). |
| `spec` | yes | string | Nonempty pack size or specification, e.g. `100 mg`, `1 kU`, `500 mL`. |
| `tax_included` | yes | boolean | Whether the quoted price includes tax (`true` or `false`). |
| `quoted_date` | yes | string | Date the quote was issued, valid ISO calendar date `YYYY-MM-DD`. |
| `source` | yes | string | Nonempty quote provenance, e.g. vendor email, quote number, URL, or supplier name. |
| `valid_until` | no | string | Optional expiry date, valid ISO calendar date `YYYY-MM-DD` and `>= quoted_date`. Omit (or use `null`) when the quote has no expiry. |

Extra keys such as `sku`, `moq`, `lead_time`, `notes`, or `vendor` are allowed on each quote object and are preserved as written.

Example `Products/<vendor>/<id>/metadata.json`:

```json
{
  "vendor": "acme",
  "id": "heparin-sodium",
  "title": "Heparin sodium, 100 mg",
  "captured": "2026-12-01",
  "stage": "library",
  "tags": ["reagent"],
  "quotes": [
    {
      "currency": "CNY",
      "unit_price": 1280.0,
      "spec": "100 mg",
      "tax_included": true,
      "quoted_date": "2026-12-01",
      "valid_until": "2027-03-01",
      "source": "vendor email 2026-12-01 (quote #Q-2026-118)",
      "sku": "H-100",
      "moq": 2,
      "lead_time": "2 weeks"
    }
  ]
}
```

Malformed quote entries are reported as `metadata.quotes.invalid` errors (rejected by `annex-lib-save`/`annex-lib-edit`). An expired quote is reported as a `metadata.quotes.expired` warning and does not make the archive fail structural checks (`ok` stays `true`), so historical records remain editable.

### Expired quote check

Run the check against a specific reference date (ISO `YYYY-MM-DD`; defaults to today UTC):

```sh
annex-lib check --as-of YYYY-MM-DD
```

For example, `annex-lib check --as-of 2026-04-01` warns about quotes whose `valid_until` is before `2026-04-01` (a quote with `valid_until` equal to the reference date is still valid). Pass the same optional `as_of` through the `annex-lib-check` tool or `check_catalog(..., as_of=...)`.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/catalog/Vendors.json presets/catalog/Products.json presets/catalog/Services.json \
  > /path/to/Catalog/config.json
```
