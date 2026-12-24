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
| `Observations.json` | `Observations` | `Observations/<id>/` | `OBS-<id>` | `observation` |

All taxon presets use flat `{id}` paths (scientific name or canonical cell-line slug in lowercase ASCII kebab-case). Taxa store taxonomic hierarchy in `metadata.json` (`scientific_name`, `common_name`, `rank`, `parent`, `phylum`, `class`, `order`, `family`, `genus`, `ncbi_taxid`, etc.); `CellLines` entries may store `organism`, `parent_line`, `tissue`, `culture_type`, `cellosaurus_id`, `atcc_id`, `biosafety`, and `source`.

`Observations` is the dedicated collection for **field sightings** (see the next section). Its `auto_id` template `{YYYY-MM-DD}-{seq:3}` allocates IDs such as `2026-05-01-001` (`OBS-2026-05-01-001`, using the save date and the next free sequence number for that day), which satisfy the shared Biota `id` format `^[a-z0-9]+(?:-[a-z0-9]+)*$` while still allowing explicit IDs such as `2018-03-14-taizhou-001` for historical EXIF backfill (`allow_explicit: true`).

## Recommended `Observations` collection convention

Biota separates **taxa** from **sightings** (the same pattern iNaturalist and GBIF use):

- **Taxa** (`Plants/`, `Animals/`, `Fungi/`, ...) store stable taxonomic knowledge — the species, its hierarchy, names and references. They change only when the taxonomy changes.
- **Sightings** are first-class `Observations/<id>/` bundles (`OBS-<id>`) in the standalone `Observations` collection. Each field sighting has its own GPS coordinates, date, EXIF-bearing photos in `assets/`, notes, tags, and an optional `taxon` link to a species card (`entry_id` such as `PL-camellia-japonica`).

The core engine stays generic: it does **not** hardcode an `observations` schema. Everything below is ordinary, config-driven field indexing, GPS indexing and validation that works for any metadata object or object array on any collection.

### Observation record shape

An `Observations/<id>/metadata.json` entry is a normal catalog record (`id`, `title`, `captured`, `stage`, `tags` are required by the preset). It adds top-level sighting fields:

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `date` | no | string | Observation date, valid ISO calendar date `YYYY-MM-DD` (e.g. from EXIF `DateTimeOriginal`). Validated by the shared `format.date` rule. |
| `lat` | no | number | Decimal WGS-84 latitude in `[-90, 90]`, finite (`int` or `float`, never a boolean). Must be paired with `lon`. Auto-indexed into `entry_gps`. |
| `lon` | no | number | Decimal WGS-84 longitude in `[-180, 180]`, finite (`int` or `float`, never a boolean). Must be paired with `lat`. Auto-indexed into `entry_gps`. |
| `alt_m` | no | number | Elevation in meters, finite; may be negative (below sea level). |
| `gps_raw` | no | string | Raw EXIF GPS string as written by the camera, e.g. `28°40'32.23"N 121°25'54.54"E`. |
| `place` | no | string | Reverse-geocoded place name, e.g. `Zhejiang, China`. |
| `source` | no | string | Identification source, e.g. `plantnet`, `inaturalist`, `field-photo`. |
| `score` | no | number | Identification confidence, finite, e.g. `0.3965`. |
| `taxon` | no | string | Linked taxon `entry_id` of the species card, e.g. `PL-camellia-japonica`. Omit it on an unidentified `stage: "draft"` sighting and set it later once identified. |
| `scientific_name` | no | string | Scientific name as recorded at the sighting, e.g. `Camellia japonica`. |
| `common_name` | no | string | Common name as recorded at the sighting, e.g. `Japanese camellia`. |
| `assets` | no | array | Bundle-relative image paths, e.g. `["assets/IMG_2018.jpeg"]`. |
| `identifications` | no | array | Optional array of identification attempts/updates (each an object such as `{"taxon", "scientific_name", "source", "score", "date", "asset"}`, appended with `$append`). |

An observation may carry any subset of these fields: an entry with only a `date`, or only an asset, is valid. When GPS is present, `lat` and `lon` must be provided together (and may be `null` together). A `null` value is treated as absent. Extra keys such as `notes`, `habitat`, `observer`, `exif`, or nested objects/lists are allowed and preserved as written.

Example `Observations/2018-03-14-taizhou-001/metadata.json`:

```json
{
  "id": "2018-03-14-taizhou-001",
  "title": "Camellia japonica in Taizhou",
  "captured": "2026-05-01",
  "stage": "library",
  "tags": ["Biota/Observations", "Field/2026"],
  "date": "2018-03-14",
  "lat": 28.6756,
  "lon": 121.4502,
  "alt_m": 12.5,
  "gps_raw": "28°40'32.23\"N 121°25'54.54\"E",
  "place": "Zhejiang, China",
  "source": "plantnet",
  "score": 0.3965,
  "taxon": "PL-camellia-japonica",
  "scientific_name": "Camellia japonica",
  "common_name": "Japanese camellia",
  "assets": ["assets/IMG_2018.jpeg"],
  "notes": "street tree, new spring leaves"
}
```

Malformed GPS values are reported as `metadata.gps.invalid` (paired finite `lat` in `[-90, 90]`, `lon` in `[-180, 180]`, optional finite `alt_m`), and a malformed top-level `date` is reported by the shared `format.date` rule as `metadata.format.date` (strict ISO `YYYY-MM-DD`, e.g. from EXIF `DateTimeOriginal`). Dates inside nested objects or array items are reported as `metadata.date.invalid`. Invalid records are rejected by `annex-lib-save`/`annex-lib-edit`. Unknown extra fields never produce errors or warnings.

### Saving observations and attaching EXIF photos

Raw photos are staged via `staged_files` into `Observations/<id>/assets/` with their original bytes and EXIF data preserved via `git-annex`. The `id` is auto-allocated from `{YYYY-MM-DD}-{seq:3}` when omitted:

```sh
annex-lib save --metadata '{"collection": "Observations", "title": "Camellia japonica at Taizhou", "captured": "2026-05-01", "stage": "library", "tags": ["Biota/Observations", "Field/2026"], "date": "2018-03-14", "lat": 28.6756, "lon": 121.4502, "alt_m": 12.5, "place": "Zhejiang, China", "source": "plantnet", "score": 0.3965, "taxon": "PL-camellia-japonica", "scientific_name": "Camellia japonica", "common_name": "Japanese camellia", "assets": ["assets/IMG_2018.jpeg"]}' \
  --staged-files /absolute/path/IMG_2018.jpeg
```

A second sighting the same day gets the next sequence number (`OBS-2026-05-01-002`); seeing the same species on another day or place just saves another `Observations` record. For historical imports, pass an explicit `id` such as `"2018-03-14-taizhou-001"` to keep the EXIF backfill slug.

### Re-identifying or correcting an observation

An unidentified sighting can be saved as `stage: "draft"` without `taxon` and identified later without moving its images. Patch the record in place with `annex-lib edit`:

```sh
annex-lib edit --path Observations/2018-03-14-taizhou-001 --revision "$REVISION" \
  --field-updates '{"taxon": "PL-camellia-japonica", "scientific_name": "Camellia japonica", "common_name": "Japanese camellia", "stage": "library"}'
```

To attach another photo and record a second identification step (e.g. crowd-sourced or a follow-up visit), append to the `identifications` array with the generic `$append` wrapper and stage the new image in the same atomic commit:

```sh
annex-lib edit --path Observations/2018-03-14-taizhou-001 --revision "$REVISION" \
  --field-updates '{"identifications": {"$append": [{"taxon": "PL-camellia-japonica", "scientific_name": "Camellia japonica", "source": "inaturalist", "score": 0.91, "date": "2018-03-14", "asset": "assets/IMG_2018_leaf.jpeg"}]}}' \
  --staged-files /absolute/path/IMG_2018_leaf.jpeg
```

Because the record lives in its own collection, identification changes never touch the photos, their paths, or the taxon card.

### GPS and tag search across observations

Sightings are searchable by GPS coordinates with `annex-lib search`: top-level `lat`/`lon` are indexed into `entry_gps`, and `--field`/`--fields` filters address any top-level observation field (plus dotted sub-fields such as `identifications.source`):

```sh
# All observations of one species inside a Zhejiang bounding box
annex-lib search --collection Observations \
  --bbox '{"lat_min": 28.6, "lat_max": 28.8, "lon_min": 121.4, "lon_max": 121.5}' \
  --field taxon=PL-camellia-japonica

# Observations within 5 km of a point, narrowed by a tag
annex-lib search --collection Observations \
  --near 28.676,121.451 --radius-km 5 --tags Biota/Observations

# Any collection's records with a GPS point near the sighting (e.g. taxon cards too)
annex-lib search --near 28.676,121.451 --radius-km 5
```

- `bbox`: WGS-84 bounding box object with `lat_min`, `lat_max`, `lon_min`, `lon_max`.
- `near` + `radius_km`: radius search around a `"lat,lon"` point within `radius_km` kilometres (Haversine distance).
- `--field KEY=VALUE` / `--fields '{...}'`: exact, case-insensitive NFKC metadata filters combined with AND; `--tags` matches a tag and its descendants (unless `--exact-tags`).

See [`docs/CATALOG.md`](../../docs/CATALOG.md#6-array-values--gps-search) for the generic array-value and GPS semantics.

### Optional: embedding observations directly on a taxon card

If you prefer fewer bundles, you can instead keep a multi-location `observations` array directly on a taxon card — e.g. `Plants/<id>/metadata.json` with `observations: [{date, lat, lon, ...}, ...]`. The engine supports that transparently with its generic mechanics: any coordinate pair in a nested object or object-array item populates `entry_gps` (reachable with `bbox` / `near` + `radius_km`), scalar sub-fields are indexed under dotted keys (`observations.source`, `observations.place`, ...) for `fields` filters and free-text search, `lat`/`lon`/`alt_m`/`date` are validated with `metadata.gps.invalid` / `metadata.date.invalid`, and `annex-lib edit` supports `{"observations": {"$append": <item or list>}}` plus `staged_files` on both `save` and `edit`. Example:

```sh
annex-lib save --metadata '{"collection": "Plants", "title": "Ginkgo biloba", "observations": [{"date": "2026-05-01", "lat": 28.6761, "lon": 121.451, "asset": "assets/IMG_2026.jpeg"}]}' \
  --staged-files /absolute/path/IMG_2026.jpeg

annex-lib edit --path Plants/ginkgo-biloba --revision "$REVISION" \
  --field-updates '{"observations": {"$append": [{"date": "2026-06-01", "lat": 28.6765, "lon": 121.4513, "asset": "assets/IMG_2026-06.jpeg", "source": "plantnet"}]}}' \
  --staged-files /absolute/path/IMG_2026-06.jpeg
```

The `Observations` collection is recommended as the primary Biota pattern because each sighting then has its own stable `entry_id`, tags, date and GPS point without rewriting a shared taxon card.

## Combine all presets into `config.json`

```sh
jq -s '{
  schema: .[0].schema,
  format: .[0].format,
  collections: (map(.collections) | add)
}' presets/biota/*.json > /path/to/Biota/config.json
```
