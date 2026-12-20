# Omepedia Presets

Schema-2 presets for a molecular & genetic biological-parts Annex Library (`-ome` scale: genes, nucleic-acid elements, plasmids, protein domains/motifs/tags/linkers/signal peptides, proteins, and multi-subunit complexes):

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Genes.json` | `Genes` | `Genes/<id>/` | `GEN-<id>` | `gene` |
| `Plasmids.json` | `Plasmids` | `Plasmids/<id>/` | `PLS-<id>` | `plasmid` |
| `Domains.json` | `Domains` | `Domains/<id>/` | `DOM-<id>` | `domain` |
| `Proteins.json` | `Proteins` | `Proteins/<id>/` | `PRO-<id>` | `protein` |
| `Complexes.json` | `Complexes` | `Complexes/<id>/` | `CPX-<id>` | `complex` |

All `id` values use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `organism`, `uniprot_id`, `pdb_ids`, `gene`, `ec_number`, `element_type`, `part_type`, `resistance`, `backbone`, `aliases`, `source`, and `sources`.

## Scope

Concrete biological parts and molecular entities only (nucleic-acid elements, plasmids, protein domains/folds/motifs/tags/linkers/signal peptides, proteins, and multi-subunit complexes). General biology concepts stay in `Wiki`, small-molecule chemicals stay in `Chemicals`, and whole organisms/cell lines stay in `Biota`.
