# Catalog configuration (`config.toml`)

`config.toml` at the root of a Library checkout declares which catalog
collections the checkout accepts and what a valid bundle name looks like.
The file is optional: without it the built-in rules in
`src/annex_library/spec.py` apply, and they describe exactly the layout in
[`CATALOG.md`](CATALOG.md).

## Why a per-checkout file

Catalog policy differs between libraries even when the layout is the same: one
checkout may accept only journal DOIs, another may also accept PubMed IDs, a
third may require a `journal` field. Encoding that policy in the checkout keeps
it reviewable in Git next to the records, instead of shipping one global rule
set or re-implementing checks per library.

The file is deliberately narrow. It selects collections, bundle names,
identifier formats and required fields. Structural checks that need code
(ISBN checksums and collisions, `Misc` id equality, video directory dates) stay
in code; the configuration is not a scripting language.


The file is read on every `check`, `save`, and `edit` call. It is not a catalog
record: changing it does not rebuild the search index and it never appears in
search results. Like the rest of the checkout, keep it in Git so rule changes
are reviewable.

## What the configuration controls

| Rule | Where it lives |
| --- | --- |
| Accepted collections | Presence of a `[collections.<name>]` table |
| Bundle directory name | `[[collections.<name>.bundles]]` patterns |
| Identifier format | `format` of a bundle rule (`doi`, `isbn`, ...) |
| Required frontmatter fields | `required` on the collection and on the matching bundle rule |
| Identifier vs. frontmatter agreement | `field` of a bundle rule |

Type checks (a field must be a nonempty string, a date must be a real date,
tags must be a list) and the collection-specific rules that are not naming
rules (ISBN collisions, Misc `id` equality, video directory dates, publication
date formats) stay in code. This is deliberate: the configuration is for
catalog policy, not for re-implementing every check.

Disabling a collection means:

- `save` and `edit` refuse new work in it (`collection_disabled`);
- `check` reports each of its records with a warning (`collection.disabled`);
- `search` and `attachments` keep working, because the index still contains
  the existing entries. Removing data is a separate, explicit operation.

## File shape

```toml
schema = 1

[collections.DOI]
# Extra fields every DOI record must carry, on top of the built-in checks.
required = ["title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type"]

# Each table is one accepted bundle directory name. Patterns are matched with
# re.fullmatch against the directory name (not the path); the whole name must
# match, so there is no room for a prefix or a suffix. Every pattern must
# capture (?P<identifier>...).
[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\.\d{4,}_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
required = ["doi"]
label = "DOI-<DOI with / encoded as _>"

[[collections.DOI.bundles]]
pattern = '^PMID-(?P<identifier>\d+)$'
format = "pmid"
field = "pmid"
required = ["pmid"]
label = "PMID-<digits>"

[[collections.DOI.bundles]]
pattern = '^arXiv-(?P<identifier>[^/\s]+)$'
format = "arxiv"
field = "arxiv_id"
required = ["arxiv_id"]
label = "arXiv-<identifier>"
```

Keys:

| Key | Required | Meaning |
| --- | --- | --- |
| `schema` | yes | Must be `1`. |
| `collections.<name>.required` | no | Frontmatter fields required for every record in the collection. |
| `collections.<name>.bundles` | yes | One or more accepted bundle names. |
| `bundles[].pattern` | yes | Python regex, fullmatch, with a named `identifier` group. |
| `bundles[].format` | yes | Named identifier validator (see below). |
| `bundles[].field` | no | Frontmatter field that must agree with the captured identifier. |
| `bundles[].required` | no | Extra required fields for records matching this rule. |
| `bundles[].decode` | no | Map applied to the captured identifier before format validation; each key replaces its first occurrence. |
| `bundles[].label` | no | Human-readable form used in diagnostics (`DOI-<DOI with / encoded as _>`). |

Unknown keys, unknown collections, unknown formats, patterns without an
`identifier` group, and invalid regexes make the whole file invalid. The
service never silently falls back to the built-in rules when a file exists but
is broken. Bundle rules are tried in file order; the first `fullmatch` wins, so
put the most specific pattern first.

## Worked example: a journal-only DOI collection

```toml
schema = 1

[collections.DOI]
required = ["title", "source", "url", "published", "captured", "stage", "tags", "authors", "version_type", "journal"]

[[collections.DOI.bundles]]
pattern = '^DOI-(?P<identifier>10\.1017_.+)$'
format = "doi"
decode = { "_" = "/" }
field = "doi"
label = "DOI-<Cambridge DOI with / encoded as _>"

[[collections.DOI.bundles]]
pattern = '^PMID-(?P<identifier>\d+)$'
format = "pmid"
field = "pmid"
required = ["pmid"]
label = "PMID-<digits>"
```

With this file:

- `DOI/DOI-10.1017_CBO9780511811166/...` is accepted; the record's `doi` field
  must still agree with the decoded identifier (`10.1017/CBO9780511811166`).
- `DOI/DOI-10.1002_smll.202311661/...` fails `check` with `doi.name` because no
  rule matches the directory name, and `save` of such a DOI fails
  `validation_failed` with the same diagnostic.
- `DOI/PMID-12345678/...` is accepted, and its record must carry
  `pmid: "12345678"`.
- Every DOI record now also needs a `journal` field; a save without one fails
  `validation_failed` with `frontmatter.required.journal`.


## Bundle names are directory names

A collection directory is fixed by the service (`DOI/`, `ISBN/`, `Misc/`,
`Bilibili/`, `YouTube/`, `Vimeo/`, `SelfHosted/`). The pattern applies to the
entry *inside* it:

```
DOI/DOI-10.1017_CBO9780511811166/...   <- the pattern sees DOI-10.1017_CBO9780511811166
```

`entry_id` remains the record path (`DOI/DOI-.../<journal>-.../<source>-glance.md`),
because that is the search hit's address. The bundle name is the short,
stable name the configuration validates.

## Identifier formats

| Format | Validates | Agreement with `field` |
| --- | --- | --- |
| `doi` | `10.<4+ digits>/...` after `normalize_doi` | DOI with `/` encoded as `_`, case-folded |
| `pmid` | digits only | exact string |
| `arxiv` | no `/` or whitespace | case-folded string |
| `isbn` | ISBN-10/13 check digit (hyphens allowed) | ISBN digits only |
| `timestamp` | `YYYYMMDDTHHMMSS.ffffffZ` | exact string |
| `video_id` | platform id: no `/`, `\`, NUL, or whitespace | exact string |
| `segment` | no `/`, `\`, NUL, or whitespace | exact string |

Formats are implemented once, in code, so every collection that names one
gets the same validation. Adding a new format is a code change; changing which
format a collection uses, or which names are accepted, is a configuration
change.

## Default rules

The default rules (used when `config.toml` is absent) are kept in
`src/annex_library/spec.py` as `DEFAULT_CONFIG`, and a copy for adoption lives
at `config.example.toml`. `tests/test_spec.py` asserts the two parse to the
same rules.

The defaults are:

- **DOI** — `DOI-<DOI>`, `PMID-<digits>`, or `arXiv-<id>`; common fields plus
  `authors`, `version_type`, and the identifier field.
- **ISBN** — `ISBN-<isbn>`; `url` is optional, publication dates may be
  `YYYY` or `YYYY-MM`.
- **Misc** — UTC timestamp bundle (`YYYYMMDDTHHMMSS.ffffffZ`), `id` must
  equal the directory.
- **SelfHosted** — any single path segment, `id` must equal the directory.
- **Bilibili / YouTube / Vimeo** — any single path segment as the platform
  id; `video_id` must equal it.

## Adoption

```bash
cp config.example.toml "$ANNEX_LIBRARY_ROOT/config.toml"
annex-lib check            # should already be ok on a clean checkout
```

Then change a pattern or a `required` list and run `annex-lib check` again.
Keep the file in the Library's Git history so a rule change is reviewable.

For a single-format checkout, copy the matching file from `presets/` instead
(`DOI.toml`, `ISBN.toml`, `Bilibili.toml`, ...). Each preset is a complete
config that enables one collection and disables the rest. To accept several
collections, keep one `schema = 1` and append the `[collections.*]` tables;
`presets/README.md` has the command.

## Out of scope (v1)

- Adding a new collection kind (it also needs scanner and index support).
- Renaming collection directories.
- Configuring the record (`*-glance.md`) file name or its directory name.
- Configuring severity of individual rules; `check` keeps its existing
  severity policy.
- Hiding disabled collections from `search`.
