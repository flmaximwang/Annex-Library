# Annex Library

Annex Library provides a local git-annex library through two equivalent surfaces
built from one tool table: a Model Context Protocol (MCP) server and the
`annex-lib` one-shot CLI. An agent skill documents the catalog rules those
surfaces enforce. Both surfaces search the catalog, locate attachments, validate
archive records, save prepared entries for every catalog collection, and edit
catalog metadata.

Both surfaces share a SQLite index built from catalog Markdown and tracked
files. The index lives outside the library checkout and can be rebuilt from the
checkout.

## Requirements

Python 3.11 or later, Git, git-annex, and an existing library checkout that
follows the [catalog layout](docs/CATALOG.md). `uv` installs the Python package,
not git-annex.

## Installation

### CLI and MCP server with uv

Install both executables (`annex-lib` and `annex-library-mcp`) from Git:

```sh
uv tool install git+https://github.com/flmaximwang/Annex-Library.git
```

Or from a local checkout:

```sh
git clone https://github.com/flmaximwang/Annex-Library.git
cd Annex-Library
uv tool install .
```

To run the CLI without installing it:

```sh
uvx --from git+https://github.com/flmaximwang/Annex-Library.git annex-lib --version
```

`uv tool dir --bin` prints the directory that receives the executables (usually
`~/.local/bin`); use it when an MCP client needs an absolute command path.

### Development checkout

```sh
git clone https://github.com/flmaximwang/Annex-Library.git
cd Annex-Library
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

## Two entry points, one rule set

| Surface | Entry point | Use it when |
| --- | --- | --- |
| MCP server | `annex-library-mcp` over stdio (default) or persistent Streamable HTTP (`--transport http`) | A long-lived MCP client should expose the tools as part of its own session and you can edit that client's configuration. Stdio keeps one process per client session; persistent HTTP serves one warm server to many sessions and clients. |
| CLI | `annex-lib <command>` | You are in a shell or a script, or an agent needs one call per process and one JSON document back. It needs no MCP configuration and works at project level. |
| Skill | [`skills/annex-library/SKILL.md`](skills/annex-library/SKILL.md) | An agent loads skills rather than MCP tools; the skill carries the catalog rules, write contract and retry semantics on top of the CLI. It requires `annex-lib` 0.4.0 or newer. |

The MCP registrations and the CLI parser are generated from the same tool table
(`src/annex_library/tool_table.py`), so tool names, arguments and descriptions
cannot drift. The CLI subcommand is the MCP tool name without the `annex-lib-`
prefix, and both return the same payloads.

The skill is documentation only. The file lives at
`skills/annex-library/SKILL.md`; how a client discovers and loads skills is
client-specific (for example, some clients read a directory under the Git root),
so link or copy it where your client expects it. This repository does not assume
automatic discovery from `skills/`.

## MCP setup

Add the following entry to the MCP client's configuration. Replace both paths
with absolute paths on your machine; the executable is in `uv tool dir --bin`
(or `.venv/bin` for the development checkout).

```json
{
  "mcpServers": {
    "annex-library": {
      "command": "/path/to/uv-tool-bin/annex-library-mcp",
      "args": ["--library", "/path/to/Library"]
    }
  }
}
```

The server uses stdio by default. Pass `--index /path/to/index.sqlite3` to use a
separate cache for the checkout. To build the index and inspect its status
without an MCP client, run `annex-library-mcp --library /path/to/Library --status`
(or `annex-lib status --library /path/to/Library`).

### Persistent HTTP mode (avoid per-session startup overhead)

Annex Library 0.5.0 can serve the same tools from one long-lived Streamable HTTP
process instead of starting a fresh stdio server for every client session. The
default transport remains `stdio`; start HTTP mode explicitly, and it listens on
`http://127.0.0.1:8765/mcp` by default:

```sh
annex-library-mcp --transport http --library /path/to/Library
```

Point the client at the URL:

```json
{
  "mcpServers": {
    "annex-library": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

When the server uses a Bearer token (`--token`, `--token-file`, or
`ANNEX_LIBRARY_TOKEN`), send the matching header:

```json
{
  "mcpServers": {
    "annex-library": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {
        "Authorization": "Bearer <token>"
      }
    }
  }
}
```

Check liveness and index status:

```sh
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/status
# when a Bearer token is configured:
curl -s -H "Authorization: Bearer $ANNEX_LIBRARY_TOKEN" http://127.0.0.1:8765/status
```

`GET /health` is unauthenticated and does not scan the catalog on disk. It
returns HTTP `200` with `status: "ok"` when the index is ready and HTTP `503`
with `status: "degraded"` when it is not, reporting `ready` and `has_error`;
the raw `last_error` text stays on `/status`. `GET /status` returns the warm
server's current status snapshot (`status_payload`) without forcing a freshness
check and is protected by the Bearer token when one is configured, whereas
`annex-lib status` performs an on-demand freshness check and prints the same
document shape. Bearer tokens must be printable ASCII without whitespace
(`0x21..0x7E`).

The main options are `--transport {stdio,http,streamable-http}` /
`ANNEX_LIBRARY_TRANSPORT` (default `stdio`; `http` is an alias for
`streamable-http`), `--host` / `ANNEX_LIBRARY_HOST` (default `127.0.0.1`),
`--port` / `ANNEX_LIBRARY_PORT` (default `8765`), `--path` /
`ANNEX_LIBRARY_HTTP_PATH` (default `/mcp`; cannot be `/health` or `/status`),
`--token` / `ANNEX_LIBRARY_TOKEN`, `--token-file`, `--stateless` /
`ANNEX_LIBRARY_STATELESS`, `--json-response`, `--session-idle-timeout` (default
`1800.0` seconds), and `--allow-remote-no-auth`. The existing `--library`,
`--index`, and `--no-watch` flags still apply.

The server binds loopback by default, and binding a non-loopback host without a
token is refused (exit code 2) unless `--allow-remote-no-auth` is explicitly
passed. Because `annex-lib-save`, `annex-lib-edit`, and `annex-lib-tag`
operate on local Git / git-annex state (and `staged_files` local paths), remote
access must use Bearer authentication over a trusted network (Tailscale, an SSH
tunnel, or an HTTPS reverse proxy) and never be exposed raw to the public
internet. See
[`docs/PERSISTENT-SERVER.md`](docs/PERSISTENT-SERVER.md) for complete macOS
`launchd` and Linux `systemd` service setup.

## CLI usage

```sh
annex-lib --version
annex-lib status --library /path/to/Library
annex-lib search --library /path/to/Library --title "conductive protein heme"
annex-lib search --library /path/to/Library --title "conductive protein heme" \
  --fmt table --keys title,collection,published,record_path
annex-lib check --library /path/to/Library --path DOI

# Hierarchical tags: subtree matching by default, exact with --exact-tags
annex-lib search --library /path/to/Library --tags Projects
annex-lib search --library /path/to/Library --tags Projects --exact-tags

# Browse the tag tree (optional --prefix / --collection filters)
annex-lib tags --library /path/to/Library --fmt tree
annex-lib tags --library /path/to/Library --prefix Projects --collection DOI

# Update tags in one atomic commit, or rename a tag subtree globally
annex-lib tag --library /path/to/Library \
  --paths DOI/DOI-10.1002_smll.202311661 \
  --add Projects/4N课题 --request-id add-4n-project
annex-lib tag --library /path/to/Library \
  --rename-from Projects/Old --rename-to Projects/New --request-id rename-projects

# Export the current search page as links plus manifest.json (CLI-only)
annex-lib search --library /path/to/Library --tags Projects/4N课题 \
  --export /path/to/out
annex-lib search --library /path/to/Library --tags Projects/4N课题 \
  --export /path/to/out --sync --fetch --link-mode symlink
```

`annex-lib` resolves the Library in this order: `--library PATH`, then
`$ANNEX_LIBRARY_ROOT`, then the Git root of the current directory when it looks
like a Library (otherwise `--library` or `$ANNEX_LIBRARY_ROOT` is required). Run
`annex-lib <command> --help`
for flags and defaults; the [skill](skills/annex-library/SKILL.md) covers the
catalog rules, required metadata and exit codes.

`search --export`, its `--sync` / `--overwrite`, `--fetch`, and `--link-mode`
options, `search --fmt table` / `--keys`, and `tags --fmt tree` are CLI-only
extensions; they are not MCP tool parameters.

Every invocation prints one JSON document on stdout by default, including
failures, and exits non-zero on error. `search` can instead render a
human-readable table with `--fmt table`; `--keys` selects its columns
(comma-separated or repeated, default `title,collection,published,record_path`).
Errors stay JSON. Object arguments accept inline JSON, `@path/to/file.json` or
`-` for stdin.

## Catalog configuration

A Library may carry an optional `config.json` at its root. It declares project-level
field format rules, enabled catalog collections, `bundle` / `entry_id` templates,
`encode` mappings, and required metadata fields. Without the file the built-in
rules match [`docs/CATALOG.md`](docs/CATALOG.md); `check`, `save`, `edit` and
`extract-metadata` read the file on every call and enforce it.

To adopt it, copy the example and review the result:

```sh
cp config.example.json /path/to/Library/config.json
annex-lib check --library /path/to/Library
```

For a single-format checkout, copy the matching file from
[`presets/`](presets/) instead (`DOI.json`, `ISBN.json`, `Bilibili.json`, ...).
Each preset is a complete config that enables one collection and disables the
others; [`presets/README.md`](presets/README.md) shows how to combine several.

Commit `config.json` with the Library so rule changes are reviewable. A broken
file is reported as `invalid_config`; it never falls back silently. Disabled
collections still search, but new saves and edits in them fail with
`collection_disabled` and `check` warns about their records. The full key
reference, defaults and a worked example are in
[`docs/CATALOG-CONFIG.md`](docs/CATALOG-CONFIG.md).

## Tools

| Tool | Function |
| --- | --- |
| `annex-lib-search` | Search by DOI, ISBN (hyphen-insensitive), title, author, hierarchical tags (subtree matching by default; `exact_tags=true` / `--exact-tags` for exact tag matching), capture dates, collection, or free text. Results group linked versions by work and identify the version that matched by short `entry_id`. `--export` is a CLI-only flag on `annex-lib search`, not an MCP tool parameter. |
| `annex-lib-tags` | List the hierarchical tag tree with direct and subtree entry counts. Filter to a subtree with `prefix` and/or by `collection`; the CLI adds `--fmt tree` for an indented text tree. |
| `annex-lib-tag` | Add, remove, replace (`set_tags`), or clear tags on one or more entries by `paths` (`entry_id`, bundle, `summary.md`, or `metadata.json`), or globally rename a tag and its descendants with `rename_from` + `rename_to`. Requires an idempotent `request_id`, optionally checks `revision` on a single entry, and commits all modified `metadata.json` files atomically. |
| `annex-lib-attachments` | List tracked attachments by `path` or short `entry_id`, including git-annex placeholders. Set `refresh_local` to `true` to check current local availability. |
| `annex-lib-check` | Report archive structure and metadata issues for a Library-relative `path` or the full checkout. |
| `annex-lib-save` | Archive a prepared entry (`metadata.json` + `summary.md`) in `DOI`, `ISBN`, `Misc`, `Bilibili`, `YouTube`, `Vimeo` or `SelfHosted`. `metadata.body` is optional (defaults to empty `summary.md`). Automatically extracts PDF metadata and enriches online via Crossref/OpenLibrary when fields are missing unless `--local` / `local=true` is passed. `staged_files` are absolute paths and `request_id` makes retries replay-safe. |
| `annex-lib-edit` | Apply `field_updates` to `metadata.json` at `path` or short `entry_id` with the expected `revision` and a stable `request_id`. |
| `annex-lib-extract-metadata` | Inspect a local PDF (or Library bundle) to extract catalog metadata locally and, unless `--local` / `local=true` is set, query Crossref or OpenLibrary when bibliography fields are missing. |

Saved layouts use `metadata.json` + pure Markdown `summary.md` in every collection: DOI writes `DOI/DOI-<doi with / as _>/`, ISBN writes `ISBN/ISBN-<isbn>/` (reusing an existing canonical directory for the same digits), SelfHosted and Misc write `<Collection>/<UTC timestamp>/`, and videos write `<Platform>/<video_id>/<author>_<YYYY-MM-DD>_<short title>/`. Staged Markdown attachments are committed as ordinary Git files; every other attachment goes to git-annex.

Save and edit return the record locator and local commit SHA on a committed change. Retry `committed_index_pending` with the same request ID and payload to recover search visibility.

For example, call `annex-lib-search` with `{"title": "conductive protein heme", "include_local_status": true}` to find matching works and include current attachment availability.

## CLI latency

These wall-clock figures are measured, not estimated. They cover a whole
`annex-lib` process against a 2,386-work, 4,854-attachment Library on an Apple
M1 Max / CPython 3.14.3, median with `[min–max]` (2026-12-09; full method and
per-case sample sizes in
[docs/measurements-cli-latency.md](docs/measurements-cli-latency.md)):

| Command | No index (build) | Fresh index, first run | Warm, non-stale | Stale index |
| --- | --- | --- | --- | --- |
| `status` | 1.65 s `[1.56–1.89]` | 1.08 s `[0.95–1.09]` | 0.93 s `[0.89–1.18]` | 1.49 s `[1.46–1.51]` |
| `search` | 1.47 s `[1.47–1.56]` | 0.78 s `[0.73–0.84]` | 0.77 s `[0.73–0.96]` | 1.50 s `[1.36–1.76]` |

A new process adopts an existing index when its snapshot digest matches instead
of rebuilding it, which is why a warm run is cheaper than the build. A missing
or stale index still costs one full build (about 1.0–1.15 s of build work plus
startup). Expect different numbers on another machine or Library. These figures
were measured on v0.3.0; v0.5.0 made `mcp` and the HTTP stack lazy imports that
load only when running the MCP server or HTTP transport, so `annex-lib` one-shot
CLI invocations no longer import them.

## Versions

Releases are tagged `v<version>` and announced on the
[releases page](https://github.com/flmaximwang/Annex-Library/releases). The
current version appears in `annex-lib --version`, in the `--status` document,
and in MCP `serverInfo`. Changes are recorded in [CHANGELOG.md](CHANGELOG.md).

## Tests

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
```
