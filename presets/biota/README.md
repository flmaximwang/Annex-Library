# Biota / Natural History Presets

Schema-2 presets for a taxonomy & natural-history Annex Library:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Animals.json` | `Animals` | `Animals/<id>/` | `AN-<id>` | `animal` |
| `Plants.json` | `Plants` | `Plants/<id>/` | `PL-<id>` | `plant` |
| `Fungi.json` | `Fungi` | `Fungi/<id>/` | `FU-<id>` | `fungus` |
| `Bacteria.json` | `Bacteria` | `Bacteria/<id>/` | `BA-<id>` | `bacterium` |
| `Archaea.json` | `Archaea` | `Archaea/<id>/` | `AR-<id>` | `archaeon` |
| `Protists.json` | `Protists` | `Protists/<id>/` | `PR-<id>` | `protist` |
| `Viruses.json` | `Viruses` | `Viruses/<id>/` | `VI-<id>` | `virus` |
| `CellLines.json` | `CellLines` | `CellLines/<id>/` | `CL-<id>` | `cell-line` |
| `References.json` | `References` | `References/<id>/` | `REF-<id>` | `reference` |

All presets use flat `{id}` paths (scientific name or canonical cell-line slug in lowercase ASCII kebab-case). Taxa store taxonomic hierarchy in `metadata.json` (`scientific_name`, `common_name`, `rank`, `parent`, `phylum`, `class`, `order`, `family`, `genus`, `ncbi_taxid`, etc.); `CellLines` entries may store `organism`, `parent_line`, `tissue`, `culture_type`, `cellosaurus_id`, `atcc_id`, `biosafety`, and `source`.

## Recommended `observations` convention

`observations` is a **recommended Biota preset convention**, not a field hardcoded in the `annex_library` core. Biota records store their sightings in one optional top-level `observations` array in `metadata.json`; the core engine's generic array-value and GPS features index, search, validate, and patch it just like any other nested/array metadata field:

- **Dotted field filters:** scalar sub-fields of `observations` items are indexed under `<field>.<subkey>` (`observations.source`, `observations.score`, `observations.place`, …) for `fields` filters and free-text search.
- **Generic GPS indexing/search:** any coordinate pair in a nested object or object-array item (including `observations[j].lat`/`lon`) populates the SQLite `entry_gps` table and is reachable with `bbox` / `near` + `radius_km` spatial search.
- **Generic validation:** any metadata object carrying `lat`/`lon` is checked with `metadata.gps.invalid` (paired finite numbers, `lat ∈ [-90, 90]`, `lon ∈ [-180, 180]`, optional finite `alt_m`), and any nested object/array item carrying `date` is checked with `metadata.date.invalid` (strict ISO `YYYY-MM-DD`). Unknown extra fields are preserved without error.
- **Generic append & attachments:** `annex-lib-edit` supports `{"<field>": {"$append": <item or list>}}` for any array field (so `{"observations": {"$append": ...}}` works) and `staged_files` on both `save` and `edit`, copied byte-for-byte with original EXIF preserved.

Species are often recorded more than once — the same plant photographed on several dates or at several GPS locations — so Biota records put those sightings in the optional top-level `observations` array (validated whenever present, on any collection). Each observation is a JSON object with the same shape, so dates, coordinates, images, and identifications stay machine-readable instead of using ad-hoc field names.

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `date` | no | string | Observation date, valid ISO calendar date `YYYY-MM-DD` (e.g. from EXIF `DateTimeOriginal`). |
| `lat` | no | number | Decimal WGS-84 latitude in `[-90, 90]`, finite (`int` or `float`, never a boolean). Must be paired with `lon`. |
| `lon` | no | number | Decimal WGS-84 longitude in `[-180, 180]`, finite (`int` or `float`, never a boolean). Must be paired with `lat`. |
| `alt_m` | no | number | Elevation in meters, finite; may be negative (below sea level). |
| `gps_raw` | no | string | Raw EXIF GPS string as written by the camera, e.g. `28°40'32.23"N 121°25'54.54"E`. |
| `asset` | no | string | Relative image path inside the bundle, e.g. `assets/IMG_2018.jpeg`. |
| `source` | no | string | Identification source, e.g. `plantnet`, `inaturalist`, `field-photo`. |
| `score` | no | number | Identification confidence, finite, e.g. `0.3965`. |
| `place` | no | string | Optional reverse-geocoded place name, e.g. `Zhejiang, China`. |

An observation may carry any subset of these fields: an entry with only a `date`, or only an `asset`, is valid. When GPS is present, `lat` and `lon` must be provided together (and may be `null` together). All of `date`, `lat`, `lon`, `alt_m`, `gps_raw`, `asset`, `source`, `score`, and `place` are optional; a `null` value is treated as absent.

Extra keys such as `notes`, `habitat`, `observer`, `exif`, or nested objects/lists are allowed on each observation object and are preserved as written.

Example `Plants/<id>/metadata.json`:

```json
{
  "id": "ginkgo-biloba",
  "title": "Ginkgo biloba",
  "scientific_name": "Ginkgo biloba",
  "common_name": "Ginkgo",
  "rank": "species",
  "captured": "2026-05-01",
  "stage": "library",
  "tags": ["Biota/Plants/Ginkgo"],
  "observations": [
    {
      "date": "2018-03-14",
      "lat": 28.6756,
      "lon": 121.4502,
      "alt_m": 12.5,
      "gps_raw": "28°40'32.23\"N 121°25'54.54\"E",
      "asset": "assets/IMG_2018.jpeg",
      "source": "plantnet",
      "score": 0.3965,
      "place": "Zhejiang, China",
      "notes": "street tree, new spring leaves"
    },
    {
      "date": "2026-05-01",
      "lat": 28.6761,
      "lon": 121.451,
      "asset": "assets/IMG_2026.jpeg",
      "source": "inaturalist",
      "score": 0.91
    },
    {
      "date": "2019-11-02",
      "alt_m": -3,
      "source": "field-photo",
      "notes": "no GPS fix; date from diary"
    }
  ]
}
```

Malformed GPS/date values are reported as `metadata.gps.invalid` (paired finite `lat` in `[-90, 90]`, `lon` in `[-180, 180]`, optional finite `alt_m`) and `metadata.date.invalid` (strict ISO `YYYY-MM-DD`), and are rejected by `annex-lib-save`/`annex-lib-edit`. An empty `observations: []` array is valid. Unknown extra fields never produce errors or warnings.

### Saving images and appending observations

Staged images are saved under the bundle's `assets_dir` (`assets/` for Biota presets) with their original bytes and EXIF data preserved verbatim (`staged_files` on both `save` and `edit` copies raw bytes through `git-annex`):

```sh
annex-lib save --metadata '{"collection": "Plants", "title": "Ginkgo biloba", "observations": [{"date": "2026-05-01", "lat": 28.6761, "lon": 121.451, "asset": "assets/IMG_2026.jpeg"}]}' \
  --staged-files /absolute/path/IMG_2026.jpeg
```

Append a new observation to an existing record by patching `observations` with the generic `$append` wrapper and staging the image:

```sh
annex-lib edit --path Plants/ginkgo-biloba --revision "$REVISION" \
  --field-updates '{"observations": {"$append": [{"date": "2026-06-01", "lat": 28.6765, "lon": 121.4513, "asset": "assets/IMG_2026-06.jpeg", "source": "plantnet"}]}}' \
  --staged-files /absolute/path/IMG_2026-06.jpeg
```

### GPS search

Observations are searchable by GPS coordinates with `annex-lib-search` — the same generic `entry_gps` search works for coordinates in `observations` or in any nested object/object array:

- `bbox`: WGS-84 bounding box object with `lat_min`, `lat_max`, `lon_min`, `lon_max`, e.g. `--bbox '{"lat_min": 28.6, "lat_max": 28.8, "lon_min": 121.4, "lon_max": 121.5}'`.
- `near` + `radius_km`: radius search around a `"lat,lon"` point within `radius_km` kilometres (Haversine distance), e.g. `--near 28.676,121.451 --radius-km 5`.
- Dotted field filters address observation sub-fields, e.g. `--fields '{"observations.source": "plantnet"}'` or `--field observations.place=Zhejiang, China`.
See [`docs/CATALOG.md`](../../docs/CATALOG.md#6-array-values--gps-search) for the generic array-value and GPS semantics.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/biota/*.json > /path/to/Biota/config.json
```
