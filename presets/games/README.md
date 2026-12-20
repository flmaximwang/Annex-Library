# Games Presets

Schema-2 presets for a games Annex Library covering board games, chess, Go, card games, tabletop RPGs, video games, puzzles, and party games:

| File | Collection | Bundle layout | `entry_id` | `kind` |
| --- | --- | --- | --- | --- |
| `Titles.json` | `Titles` | `Titles/<game>/` | `GM-<game>` | `game-title` |
| `Rules.json` | `Rules` | `Rules/<game>/<id>/` | `RUL-<game>_<id>` | `game-rule` |
| `Patterns.json` | `Patterns` | `Patterns/<game>/<id>/` | `PAT-<game>_<id>` | `game-pattern` |
| `Guides.json` | `Guides` | `Guides/<game>/<id>/` | `GD-<game>_<id>` | `game-guide` |
| `Paths.json` | `Paths` | `Paths/<game>/<id>/` | `PTH-<game>_<id>` | `game-path` |
| `References.json` | `References` | `References/<id>/` | `REF-<id>` | `reference` |

All identifiers (`game`, `id`) use lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). Optional `metadata.json` fields include `genre`, `difficulty`, `aliases`, `source`, and `sources`. Binary attachments such as `.sgf`, `.pgn`, diagrams, screenshots, and save files belong under `<bundle>/assets/` and are managed by `git-annex`.
