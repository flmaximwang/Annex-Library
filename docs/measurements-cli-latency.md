# CLI latency measurements

Measured 2026-12-09 for `annex-library-nrs.3` (CLI latency after the multi-process
index fix). Numbers are wall-clock time around a whole process:

```sh
python -m annex_library.cli <command> --library <Library> --index <index path>
```

Median with `[min–max]` across runs. Warm = repeated runs against an index that is
already fresh; fresh = the first CLI process after a build; stale = the index no
longer matches the catalog. The Library was only read: every index lived at a
temporary `--index` path.

## Machine and Library

| Item | Value |
| --- | --- |
| Machine | MacBook Pro 18,2, Apple M1 Max, 32 GB RAM |
| OS / Python | macOS 27.0.1 / CPython 3.14.3 |
| Library | `~/digitalmind/Library` at `7c89360` |
| Entries | 2,386 works, 4,854 attachments, 2 diagnostics |
| Commands measured | `status`; `search --title nanowire --limit 5` |

## After the fix

| Command | No index (build) | Fresh index, first run | Warm, non-stale | Stale index |
| --- | --- | --- | --- | --- |
| `status` | 1.65 s `[1.56–1.89]` | 1.08 s `[0.95–1.09]` | 0.93 s `[0.89–1.18]` | 1.49 s `[1.46–1.51]` |
| `search` | 1.47 s `[1.47–1.56]` | 0.78 s `[0.73–0.84]` | 0.77 s `[0.73–0.96]` | 1.50 s `[1.36–1.76]` |

Sample sizes: 3 builds, 3 first runs, 15 warm runs, 4 stale runs per command.

Stale timings were taken on a `git clone --shared` of the real Library at the same
revision (same 2,386 entries, annex content absent); one `*-glance.md` file was
appended before each run so the next process had to rebuild. The real Library was
never made stale.

## Before the fix (for comparison)

Every CLI process rebuilt the index because `ensure_fresh()` forced a full
rebuild whenever a new manager had no `state.stats`:

| Command | Build | Every later run |
| --- | --- | --- |
| `status` | 1.55 s | 1.58 s `[1.51–2.26]` |
| `search` | 1.53 s | 1.65 s `[1.47–2.39]` |

So a warm `status` went from ~1.58 s to ~0.93 s and a warm `search` from ~1.65 s
to ~0.77 s; the stale and build cases stayed at roughly one rebuild (~1.5 s).

## Where the remaining time goes

- ~0.56 s: interpreter start plus imports. `import annex_library.cli` pulls in
  `mcp` (357 ms) through `annex_library.server`; a bare interpreter is 0.01 s.
  These 2026-12-09 measurements were taken on v0.3.0; v0.5.0 made `mcp` and the
  HTTP imports lazy in `server.py`, loading them only when running the MCP
  server or HTTP transport, so current CLI startup no longer pays that cost
  (the figures above were not re-measured).
- ~0.15–0.18 s: the freshness check (`catalog_snapshot` over 5,240 tracked files;
  `head_revision` is ~9 ms).
- The rest: the query itself, plus for `status` a second snapshot inside
  `describe()` (~0.15 s), which is why warm `status` is slower than warm `search`.

The fix does not remove the snapshot: it removes the redundant rebuild. A stale
index and a missing index still cost one full build (~1.0–1.15 s of build work,
plus startup).
