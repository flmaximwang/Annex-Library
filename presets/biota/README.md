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
