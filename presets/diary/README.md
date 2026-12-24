# Diary Preset

Schema-2 preset for a personal diary Annex Library organized by date and topic (`YYYY/MM/DD/Topic`):

| File | Collection | Bundle layout | `entry_id` | `auto_id` | `kind` |
| --- | --- | --- | --- | --- | --- |
| `Diary.json` | `Diary` | `Diary/<year>/<month>/<day>/<topic>/` | `DIARY-<year>-<month>-<day>_<topic>` | `slug` → `topic` (`allow_explicit: true`) | `diary-entry` |

## Bundle contents

Every diary entry bundle under `Diary/<year>/<month>/<day>/<topic>/` stores:

- `metadata.json` — structured fields (`year`, `month`, `day`, `topic`, `title`, `captured`, `stage`, `tags`, plus optional fields below).
- `summary.md` — Markdown text description / diary prose (passed as `metadata.body` on `annex-lib-save` and full-text indexed for search).
- `assets/` — attachments (photos, screenshots, audio/voice memos, videos, PDFs, or supplementary files) staged via `staged_files`; binary/media attachments are managed by `git-annex`, while `.md` attachments stay in Git.

## Field rules

- `year`: 4-digit year string (`^\d{4}$`, e.g. `"2026"`).
- `month`: 2-digit zero-padded month string (`^(?:0[1-9]|1[0-2])$`, e.g. `"12"`).
- `day`: 2-digit zero-padded day string (`^(?:0[1-9]|[12]\d|3[01])$`, e.g. `"24"`).
- `topic`: lowercase ASCII kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`). When omitted on `save`, `auto_id` derives an ASCII kebab-case slug from `title` (non-ASCII titles fall back to a deterministic `item-<hash>` or `<ascii-prefix>-<hash>`); pass an explicit ASCII kebab-case `topic` for human-readable directory names.
- `stage`: `draft | library | deprecated | archived` (defaults to `library` on `save`).
- `captured`: `YYYY-MM-dd` (defaults to today UTC on `save`).
- `date` (optional): strict calendar `YYYY-MM-dd` matching `<year>-<month>-<day>`.

Optional `metadata.json` fields include `date`, `time`, `location`, `mood`, `weather`, `people`, `source`, and `sources`.

## Usage

Copy `Diary.json` directly as `config.json` at the root of a Diary Annex Library:

```sh
cp presets/diary/Diary.json /path/to/Diary/config.json
annex-lib check --library /path/to/Diary
```
