# Omepedia Presets

Schema-2 presets for a molecular, genetic & pathway biological-parts Annex Library (`-ome` scale):

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Elements.json` | `Elements` | `Elements/<id>/` | `ELE-<id>` | `element` |
| `Genes.json` | `Genes` | `Genes/<id>/` | `GEN-<id>` | `gene` |
| `Plasmids.json` | `Plasmids` | `Plasmids/<id>/` | `PLS-<id>` | `plasmid` |
| `Domains.json` | `Domains` | `Domains/<id>/` | `DOM-<id>` | `domain` |
| `Proteins.json` | `Proteins` | `Proteins/<id>/` | `PRO-<id>` | `protein` |
| `Complexes.json` | `Complexes` | `Complexes/<id>/` | `CPX-<id>` | `complex` |
| `Pathways.json` | `Pathways` | `Pathways/<id>/` | `PWY-<id>` | `pathway` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `element_type` (for `Elements`: promoters, enhancers, silencers, insulators, operators, RBS, terminators, ori, recombination sites, RNA regulatory elements), `gene_type` (for `Genes`), `part_type` (for `Domains`), `pathway_type` (for `Pathways`), `organism`, `uniprot_id`, `pdb_ids`, `gene`, `ec_number`, `resistance`, `backbone`, `aliases`, `source`, and `sources`.

## Scope

Concrete biological parts, molecular entities, and concrete cellular pathways only. General biology textbook concepts stay in `Wiki`, small-molecule chemicals stay in `Chemicals`, and whole organisms/cell lines stay in `Biota`.
