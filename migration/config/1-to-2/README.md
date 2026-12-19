# Migrating catalog config from schema 1 to schema 2

Schema 2 makes the catalog configuration explicit and removes the schema-1 compatibility paths. The standalone migration script in this directory upgrades a schema-1 `config.json` in place, prints a reviewable diff with `--dry-run`, and can write to another path with `--output`.

The script needs Python 3.11 or newer and uses only the standard library:

```sh
./migration/config/1-to-2/migrate.py /path/to/Library --dry-run
```

`TARGET` may be a Library checkout directory containing `config.json` or a direct path to a JSON config file. The migration adds the explicit schema-2 collection keys for the seven built-in collections and preserves existing templates, formats, required fields, unknown keys, and custom collections verbatim.

## Breaking changes

- **`config.json` is now required.** Schema 2 has no built-in `DEFAULT_CONFIG` fallback. A Library checkout must carry a `config.json` at its root; when it is absent, commands fail loudly instead of silently using built-in defaults. Start from `config.example.json`, a file under `presets/`, or a migrated config.
- **`schema: 1` is rejected loudly.** There is no runtime compatibility fallback or automatic upgrade: a schema-1 config fails with an unsupported-schema error and must be migrated with this script.
- **Arbitrary safe collection names are allowed.** Schema 1 only recognized the seven built-in collections. Schema 2 accepts any safe directory name under `collections` (for example `Cheatsheet` or `Ops`), so custom collections can define their own templates, kinds, ID generation, and attachment directory. `config.example.json` and `presets/*.json` also serve as templates for these custom collections.
- **Collection keys are explicit.** Schema 2 spells out behavior that schema 1 hard-coded:
  - `classification` — identifier classification for collections that use one (`"doi"` for DOI, `"isbn"` for ISBN).
  - `auto_id` — automatic ID strategy for collections whose IDs are allocated by the service (`"utc_timestamp"` for `Misc` and `SelfHosted`, `"slug"`, or a template such as `"{YYYY-MM-DD}-{seq:3}"` for custom collections). Omitted for `DOI`, `ISBN`, and the video collections, whose identifier comes from metadata.
  - `assets_dir` — bundle-relative directory for attachments (`"assets"` for `Misc`, `SelfHosted`, `Bilibili`, `YouTube`, and `Vimeo`; omitted for `DOI` and `ISBN`, whose attachments live at the bundle root).
  - `kind` — record kind recorded for the collection (`"paper"`, `"book"`, `"misc-note"`, `"document"`, `"video-summary"`, or a custom collection's own kind).
  - `case_insensitive` — whether bundle/template matching ignores case (`true` for `DOI`).
- **`annex-lib save` requires explicit `metadata.collection`.** Callers must pass the target collection in `metadata.collection` (including through the MCP tool) instead of relying on implicit collection inference; the collection must be enabled in `config.json`.
- **`annex-lib check` ignores unconfigured top-level directories.** Only directories named in `collections` are validated. Records in top-level directories that are not in `collections` no longer produce `collection.disabled` warnings and are left alone.
- **`annex-lib search` adds `--field key=value` and MCP `fields`.** Filter on exact metadata fields in addition to the existing search parameters, for example `annex-lib search --library /path/to/Library --field stage=library` (MCP: pass the corresponding `fields` object).

## Migration procedure

1. Commit the current `config.json` (or make sure the old version is in Git) so you can review and roll back the change:

   ```sh
   git -C /path/to/Library add config.json
   git -C /path/to/Library commit -m "Save schema-1 config before migration"
   ```

2. Preview the migration without touching disk:

   ```sh
   ./migration/config/1-to-2/migrate.py /path/to/Library --dry-run
   ```

   The script prints a unified diff. To write the migrated config somewhere else for review or CI instead of overwriting the source, use `--output`:

   ```sh
   ./migration/config/1-to-2/migrate.py /path/to/Library --output /tmp/config.schema2.json
   ```

3. Apply the migration in place. The script writes atomically via a temporary file in the same directory and preserves the trailing newline, two-space indentation, and non-ASCII characters:

   ```sh
   ./migration/config/1-to-2/migrate.py /path/to/Library
   ```

4. Validate the checkout and inspect its status:

   ```sh
   annex-lib check --library /path/to/Library
   annex-lib status --library /path/to/Library
   ```

5. Exercise the new field filter and confirm the catalog is searchable:

   ```sh
   annex-lib search --library /path/to/Library --field stage=library
   ```

6. Review and commit the migrated `config.json`:

   ```sh
   git -C /path/to/Library diff -- config.json
   git -C /path/to/Library add config.json
   git -C /path/to/Library commit -m "Migrate catalog config to schema 2"
   ```

If the migrated config contains user-supplied values for any schema-2 key already (for example a custom `assets_dir`), the migration's `setdefault` behavior keeps those values.

## Rollback

Restore the pre-migration file from Git and rerun your checks against the schema-1 tooling:

```sh
git -C /path/to/Library checkout -- config.json
```

## Custom collection example

Custom collections are ordinary `collections` entries with a safe directory name (a single path segment: no `/` or `\`, not `.` or `..`, and no leading dot or control characters), a `bundle`/`entry_id` template, and an explicit `kind`. `auto_id` selects how the service allocates `id` for new records: `"slug"` derives a title slug, while a template such as `"{YYYY-MM-DD}-{seq:3}"` produces IDs like `2026-11-21-001`.

This complete schema-2 `config.json` enables two custom collections alongside the shared format rules:

```json
{
  "schema": 2,
  "format": {
    "stage": "^library$",
    "published": "YYYY-MM-dd",
    "captured": "YYYY-MM-dd"
  },
  "collections": {
    "Cheatsheet": {
      "bundle": "{id}",
      "entry_id": "{id}",
      "auto_id": "slug",
      "assets_dir": "assets",
      "kind": "cheatsheet",
      "required": [
        "id",
        "title",
        "source",
        "url",
        "captured",
        "stage",
        "tags"
      ],
      "format": {
        "id": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    },
    "Ops": {
      "bundle": "{id}",
      "entry_id": "{id}",
      "auto_id": "{YYYY-MM-DD}-{seq:3}",
      "assets_dir": "assets",
      "kind": "ops-note",
      "required": [
        "id",
        "title",
        "source",
        "url",
        "captured",
        "stage",
        "tags"
      ],
      "format": {
        "id": "^\\d{4}-\\d{2}-\\d{2}-\\d{3}$",
        "published": [
          "YYYY-MM-dd",
          "^\\d{4}$",
          "^unknown$"
        ]
      }
    }
  }
}
```

With this config, bundles are stored under `Cheatsheet/<id>/` and `Ops/<id>/`, attachments under each bundle's `assets/` directory, and saves must pass `metadata.collection` as `Cheatsheet` or `Ops`. Adjust `format.id` (and the required fields) to match the identifiers your workflow produces.
