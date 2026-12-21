# Persistent Streamable HTTP MCP server

`annex-library-mcp` serves Annex Library over the Model Context Protocol (MCP).
Its default transport remains `stdio`, so existing client configurations keep
working. Version 0.5.0 adds a persistent Streamable HTTP mode for running one
warm server per Library, shared by many client sessions and machines.

## Why persistent HTTP mode

A stdio MCP server starts a new process for every client session. Persistent
HTTP mode eliminates the per-session startup work:

- **No Python + `mcp` import startup.** Each stdio session pays about 0.56 s to
  start the interpreter and import the dependencies (see
  [`measurements-cli-latency.md`](measurements-cli-latency.md)).
- **No initial index adoption or snapshot check per session.** The server builds
  or adopts the index once and serves all sessions from that snapshot.
- **A warm SQLite connection.** Queries reuse the open index connection instead
  of reopening it for each process.
- **A continuously running filesystem watchdog.** The refresh watchdog keeps the
  index current while clients come and go.

Use persistent HTTP mode when several MCP clients or sessions talk to the same
Library at once, when startup latency matters, or when a server should stay
available across client restarts.

## Quick start and configuration

Start the server with the Library path:

```sh
annex-library-mcp --transport http --library /path/to/Library
```

It listens on `http://127.0.0.1:8765/mcp` by default. The standard transport
stays `stdio` when `--transport` (or `ANNEX_LIBRARY_TRANSPORT`) is omitted.

To protect the endpoint with a Bearer token, keep the secret in a file readable
only by your user:

```sh
mkdir -p ~/.config/annex-library
python3 - <<'PY'
import pathlib, secrets
path = pathlib.Path.home() / ".config/annex-library/token"
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(secrets.token_urlsafe(32))
path.chmod(0o600)
PY
annex-library-mcp --transport http --library /path/to/Library \
  --token-file ~/.config/annex-library/token
```

### Flags and environment variables

| CLI flag | Environment variable | Default | Notes |
| --- | --- | --- | --- |
| `--transport {stdio,http,streamable-http}` | `ANNEX_LIBRARY_TRANSPORT` | `stdio` | `http` is an alias for `streamable-http`. |
| `--host HOST` | `ANNEX_LIBRARY_HOST` | `127.0.0.1` | Loopback only by default. |
| `--port PORT` | `ANNEX_LIBRARY_PORT` | `8765` | Valid range `1..65535`. |
| `--path PATH` | `ANNEX_LIBRARY_HTTP_PATH` | `/mcp` | MCP endpoint path; cannot be `/health` or `/status`. |
| `--token TOKEN` | `ANNEX_LIBRARY_TOKEN` | none | Bearer token. Mutually exclusive with `--token-file`. |
| `--token-file PATH` | none | none | UTF-8 file containing the token. Overrides `ANNEX_LIBRARY_TOKEN`, is mutually exclusive with `--token`, and keeps the secret out of process argv. |
| `--allow-remote-no-auth` | none | off | Explicit opt-in to bind a non-loopback host without a token; prints a warning. |
| `--stateless` | `ANNEX_LIBRARY_STATELESS` | off | Opt in to stateless MCP sessions; the default is stateful sessions. |
| `--json-response` | none | off | Return JSON instead of an SSE stream on MCP POST responses when desired. |
| `--session-idle-timeout SECONDS` | none | `1800.0` | Idle expiry for stateful sessions; `<= 0` disables idle expiry. |
| `--library PATH` | `ANNEX_LIBRARY_ROOT` | none (required) | Existing flag; Library checkout path. |
| `--index PATH` | `ANNEX_LIBRARY_INDEX` | user cache | Existing flag; SQLite index path, must live outside the checkout. |
| `--no-watch` | `ANNEX_LIBRARY_WATCH=0` | watchdog on | Existing flag; disables the refresh watchdog. |
| `--sync-interval SECONDS` | `ANNEX_LIBRARY_SYNC_INTERVAL` | disabled | Periodic background sync interval; `0` or unset disables. Negative values are rejected. |
| `--sync-on-write` | `ANNEX_LIBRARY_SYNC_ON_WRITE` | off | Trigger an asynchronous debounced background sync after a committed HTTP write. |
| `--sync-debounce SECONDS` | `ANNEX_LIBRARY_SYNC_DEBOUNCE` | `3.0` | Debounce delay after a write; must be non-negative and finite. |
| `--sync-content-remote REMOTE` | `ANNEX_LIBRARY_SYNC_CONTENT_REMOTE` | none | git-annex remote for `git annex copy --to <remote> --auto`; validates remote names. |
| `--sync-get` | `ANNEX_LIBRARY_SYNC_GET` | off | Run `git annex get --auto` during background sync to fetch local `wanted` content. |
| `--budget-gib GIB` | `ANNEX_LIBRARY_BUDGET_GIB` | disabled | Local annex content budget in GiB; `0` or unset disables. Negative values are rejected. |
| `--budget-interval SECONDS` | `ANNEX_LIBRARY_BUDGET_INTERVAL` | `900.0` | Seconds between disk budget checks; must be positive and finite. |
| `--budget-mode {disk,content}` | `ANNEX_LIBRARY_BUDGET_MODE` | `disk` | `disk` counts unlocked worktree copies too; `content` counts annex objects only. |
| `--budget-grace-days DAYS` | `ANNEX_LIBRARY_BUDGET_GRACE_DAYS` | `14.0` | Minimum age since first added to Git before a file is eligible for eviction. |
| `--budget-require-remote REMOTE` | `ANNEX_LIBRARY_BUDGET_REQUIRE_REMOTE` | none | Require a remote copy (`--in=<remote>`) before local eviction; defaults to `--sync-content-remote`. |
| `--budget-dry-run` | `ANNEX_LIBRARY_BUDGET_DRY_RUN` | off | Report planned evictions without dropping files. |

All maintenance flags and `ANNEX_LIBRARY_*` maintenance variables apply
**only** to persistent Streamable HTTP mode (`--transport http` /
`streamable-http`). They are ignored by `stdio`, `--status`, `--rebuild`, and
the `annex-lib` CLI, and maintenance never starts in those modes. Maintenance
is off by default: the server starts no maintenance thread unless at least one
of `--sync-interval`/`--sync-on-write` or `--budget-gib` is configured.

## Background maintenance (opt-in)

Persistent HTTP servers can keep a shared Library synchronized and keep local
annex storage under a configured budget without committing catalog edits or
dropping files unsafely. A single serialized background worker runs both sync
and budget passes (never concurrently); when both are due, sync runs first.
Startup delays are capped by the configured interval so server startup stays
immediate.

### Safe background sync

Sync is triggered periodically (`--sync-interval`), after committed HTTP
writes (`--sync-on-write`, coalescing rapid writes for `--sync-debounce`
seconds), or both. Every pass:

- Acquires the shared archive write lock (`annex-library-write.lock`) and does
  not hold the catalog manager lock during Git/git-annex network I/O, so
  concurrent `search`, attachment and `/status` requests stay responsive.
- Never runs `git annex add` and never commits dirty or untracked worktree
  files. Plain Git checkouts only use `git pull --ff-only` and `git push`.
- On git-annex checkouts copies local content to `--sync-content-remote` with
  `git annex copy --to <remote> --auto`, syncs Git and git-annex branches with
  `git annex sync --no-commit --no-content`, and optionally fetches `wanted`
  content with `git annex get --auto` when `--sync-get` is set.
- Never calls `git annex pull --content`. Pulling always uses
  `git annex pull --no-content` followed by a safe `git annex get` (with
  `--auto` when `git annex wanted here` is non-empty, and `--from <remote>`
  when a remote is specified), so local PDFs and other present files are never
  dropped merely because local `wanted` settings exclude them.
- Refreshes the index only when HEAD changed, content was fetched, or the index
  is stale.

### Safe local disk budget eviction

When `--budget-gib` is set, each budget pass measures the local annex object
store with a pure-Python walk that deduplicates hardlinks (and, in `disk`
mode, includes unlocked worktree copies when `annex.thin` is false). If usage
is at or below the budget, the pass is a no-op (`status: "within_budget"`).
Otherwise it computes `usage_bytes - int(budget_bytes * 0.95)` (5% hysteresis)
and evicts oldest-first with largest-size as the tie-breaker. Safety rules:

- Only files with a verified second copy are candidates:
  `git annex find --in=here --in=<effective budget remote>` when
  `--budget-require-remote`/`--sync-content-remote` is set, otherwise
  `git annex find --in=here --copies=2`. A file that exists only locally is
  never dropped.
- Protected document/code/image extensions are never dropped (`.md`,
  `.markdown`, `.txt`, `.json`, `.yaml`, `.yml`, `.toml`, `.csv`, `.tsv`,
  `.bib`, `.ris`, `.tex`, `.html`, `.htm`, `.xml`, `.ipynb`, `.py`, `.sh`,
  `.js`, `.ts`, `.css`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.svg`,
  `.heic`).
- Files first added to Git more recently than `--budget-grace-days` (or with
  no discoverable first-added timestamp) are skipped.
- Drops run in batches of 50 with `git annex drop -- <paths>` and never use
  `--force`. Both locked symlinks and unlocked regular files are verified;
  if git-annex dropped the object but left an unlocked full worktree copy, the
  worktree is restored to the pointer blob from `git cat-file -p :<path>` and
  `git update-index --refresh -- <path>` is run.
- `--budget-dry-run` reports the same selected plan (counts and bytes) with
  `status: "dry_run"` and drops nothing. After real drops the SQLite index is
  refreshed so attachment `local_present`/`local_content` reflects the change
  immediately.

### `/status` maintenance fields

When maintenance is attached (only in persistent HTTP mode with maintenance
enabled), `GET /status` adds a `maintenance` object with `sync` and `budget`
sections; without maintenance the payload shape is unchanged and the
`maintenance` key is omitted. Each section includes `enabled`, `running`,
its configuration (`interval`, `on_write`, `debounce`, `content_remote`,
`get`; `budget_gib`, `interval`, `mode`, `grace_days`, `effective_remote`,
`dry_run`), and the last run's `last_run_at` (UTC ISO timestamp),
`last_status`, `last_error`, `last_duration_ms`, and `last_result`.

```json
{
  "maintenance": {
    "sync": {
      "enabled": true,
      "interval": 300.0,
      "last_status": "synced",
      "last_error": null
    },
    "budget": {
      "enabled": true,
      "budget_gib": 20.0,
      "mode": "disk",
      "last_status": "within_budget"
    }
  }
}
```

Errors are reported to stderr as concise one-line messages and recorded in
`last_error`; a failed sync or budget pass never crashes the maintenance
worker or the HTTP server.

## Endpoints and session modes

| Method and path | Authentication | Purpose |
| --- | --- | --- |
| `POST /mcp`, `GET /mcp`, `DELETE /mcp` (or `--path`) | `Authorization: Bearer <token>` when a token is configured | MCP Streamable HTTP endpoint. |
| `GET /health` | None | Lightweight liveness/readiness JSON check with `status` (`"ok"` or `"degraded"`), `service`, `version`, `transport`, `ready`, and `has_error`. Returns HTTP `200` when ready and HTTP `503` when not ready. It does not scan the catalog on disk; the detailed `last_error` text stays on authenticated `GET /status`. |
| `GET /status` | `Authorization: Bearer <token>` when a token is configured | JSON index status (`status_payload`, the same fields as `--status` / `annex-lib status`) from the warm server's current snapshot. |

Check the running server:

```sh
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/status
# when a Bearer token is configured:
curl -s -H "Authorization: Bearer $ANNEX_LIBRARY_TOKEN" http://127.0.0.1:8765/status
```

`GET /status` returns the warm server's current snapshot (`status_payload(manager)`)
without forcing a freshness check; `annex-lib status` performs an on-demand
freshness check before printing the same document shape. `GET /health` omits the
raw `last_error` text so an unauthenticated caller only sees `has_error: true`;
authenticated `GET /status` still returns the detailed `last_error`.

Stateful MCP sessions are the default: the server keeps session state between
requests and expires idle sessions after `--session-idle-timeout` seconds
(default `1800.0`; a value `<= 0` disables idle expiry). Pass `--stateless` (or
set `ANNEX_LIBRARY_STATELESS`) to disable server-side session state, which is
useful across service restarts when clients do not re-initialize sessions. Pass
`--json-response` when a client or proxy prefers JSON rather than an SSE stream
for MCP POST responses.

## Security and remote access

- **Loopback by default.** The server listens on `127.0.0.1:8765`. Loopback
  DNS-rebinding protection is enabled for every loopback host variant
  (`127.0.0.0/8`, `localhost` case-insensitively, and `::1` / `[::1]`) and
  rejects an invalid `Host` (`421`) or `Origin` (`403`) on `/mcp`, `/health`,
  and `/status`.
- **Bearer authentication.** `--token`, `--token-file`, and
  `ANNEX_LIBRARY_TOKEN` protect `/mcp` and `/status` with
  `Authorization: Bearer <token>`. Tokens must be non-empty printable ASCII
  without whitespace or control characters (`0x21..0x7E`), for example
  `secrets.token_urlsafe(32)`; non-ASCII or whitespace-containing tokens are
  rejected, and the secret is never echoed in error messages, logs, or
  `HttpConfig` representations. `--token-file` and `--token` are mutually
  exclusive; `--token-file` overrides `ANNEX_LIBRARY_TOKEN` and keeps the secret
  out of process argv. Store the file with `chmod 600` and never commit it.
- **Non-loopback bindings require authentication.** Binding a non-loopback host
  such as `0.0.0.0` or a Tailscale IP without a token is refused with exit code
  2. Passing `--allow-remote-no-auth` explicitly opts out of that check and
  prints a warning; it is not recommended.
- **Remote writes stay local.** `annex-lib-save`, `annex-lib-edit`, and
  `annex-lib-tag` operate on local Git/git-annex state (and `staged_files`
  local paths for `annex-lib-save`). Any remote exposure must use Bearer
  authentication over a trusted network (Tailscale, an SSH tunnel, or an HTTPS
  reverse proxy) and must never be exposed raw to the public internet.

### SSH port forwarding (no remote binding)

Keep the server on loopback on the remote host and forward a local port over
SSH:

```sh
ssh -N -L 8765:127.0.0.1:8765 server
```

The local MCP client then connects to `http://127.0.0.1:8765/mcp`. No token is
required for this setup because the server never binds a non-loopback address;
use one anyway if you also want authenticated access from the host itself.

### Tailscale binding example

Bind the server to the machine's Tailscale IP and protect it with a token file:

```sh
annex-library-mcp --transport http --host 100.64.0.10 --port 8765 \
  --library /path/to/Library --token-file ~/.config/annex-library/token
```

Clients on the tailnet use `http://100.64.0.10:8765/mcp` with the matching
`Authorization: Bearer <token>` header. A non-loopback bind without a token is
rejected unless `--allow-remote-no-auth` is passed, and a Tailscale ACL should
still restrict who can reach the port.

For a public hostname, terminate HTTPS at a reverse proxy (for example Caddy or
nginx), forward the `Authorization` header, and keep the upstream server on
`127.0.0.1` (or the Tailscale interface) with a token configured. When the
upstream server binds `127.0.0.1`, the proxy must rewrite the `Host` header to
the loopback address and port the server listens on (and either send an allowed
`Origin` or omit it for browser clients), because loopback DNS-rebinding
protection rejects foreign `Host` and `Origin` values on every route:

- Caddy: `reverse_proxy 127.0.0.1:8765 { header_up Host 127.0.0.1:8765 }`
  (set `header_up Origin http://127.0.0.1:8765` or strip the client `Origin`
  for browser requests if needed).
- nginx: `proxy_set_header Host 127.0.0.1:8765;` (and
  `proxy_set_header Origin http://127.0.0.1:8765;` or clear `Origin` for
  browser clients).

Alternatively, bind the upstream server to its Tailscale or other non-loopback
address with a Bearer token configured; non-loopback bindings do not apply the
loopback Host/Origin allowlist and still require authentication.

## macOS persistence (`launchd` LaunchAgent)

A per-user LaunchAgent starts the server at login, keeps it alive after crashes,
and can be restarted after configuration changes with `launchctl kickstart -k`. Use absolute paths throughout:
`launchd` does not expand `~`. Find the installed executable with
`uv tool dir --bin`, and include `/opt/homebrew/bin` (Apple Silicon Homebrew)
and `/usr/local/bin` (Intel Homebrew) on `PATH` so `git` and `git-annex` resolve
for save and edit tools.

Create `~/Library/LaunchAgents/com.annex-library.mcp.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.annex-library.mcp</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/you/.local/bin/annex-library-mcp</string>
        <string>--transport</string>
        <string>http</string>
        <string>--library</string>
        <string>/Users/you/Library</string>
        <string>--index</string>
        <string>/Users/you/Library/Caches/annex-library/index-v1.sqlite3</string>
        <string>--token-file</string>
        <string>/Users/you/.config/annex-library/token</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>/Users/you/Library/Logs/annex-library-mcp.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/you/Library/Logs/annex-library-mcp.err.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/Users/you/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
```

Replace `/Users/you` with your home directory. The `--token-file` pair is
optional: omit both lines if the server stays on loopback and you do not want
Bearer authentication. Leave it in if remote or forwarded access is possible.
`RunAtLoad` starts the server when the agent loads at login, and `KeepAlive`
relaunches it if it exits. Create the log directory first if needed:

```sh
mkdir -p ~/Library/Logs ~/Library/LaunchAgents
plutil -lint ~/Library/LaunchAgents/com.annex-library.mcp.plist
```

Load, restart, and unload the agent:

```sh
# Load and start (or reload after editing the plist):
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.annex-library.mcp.plist

# Restart after editing the plist or the Library configuration:
launchctl kickstart -k gui/$(id -u)/com.annex-library.mcp

# Check state and logs:
launchctl print gui/$(id -u)/com.annex-library.mcp
tail -f ~/Library/Logs/annex-library-mcp.err.log

# Stop and unload:
launchctl bootout gui/$(id -u)/com.annex-library.mcp
```

After editing the plist, run `launchctl bootout` followed by `launchctl
bootstrap` if `kickstart -k` does not pick up the new definition.

### LaunchAgent with background maintenance

Add the maintenance arguments (or matching `ANNEX_LIBRARY_*` keys under
`EnvironmentVariables`) to the same LaunchAgent, then bootstrap it again. For
example, sync every 5 minutes and after writes, upload content to the `cos`
remote, and keep local annex content under 20 GiB with a dry-run first:

```xml
    <key>ProgramArguments</key>
    <array>
        <string>/Users/you/.local/bin/annex-library-mcp</string>
        <string>--transport</string>
        <string>http</string>
        <string>--library</string>
        <string>/Users/you/Library</string>
        <string>--index</string>
        <string>/Users/you/Library/Caches/annex-library/index-v1.sqlite3</string>
        <string>--token-file</string>
        <string>/Users/you/.config/annex-library/token</string>
        <string>--sync-interval</string>
        <string>300</string>
        <string>--sync-on-write</string>
        <string>--sync-debounce</string>
        <string>5</string>
        <string>--sync-content-remote</string>
        <string>cos</string>
        <string>--sync-get</string>
        <string>--budget-gib</string>
        <string>20</string>
        <string>--budget-require-remote</string>
        <string>cos</string>
        <string>--budget-grace-days</string>
        <string>14</string>
        <string>--budget-dry-run</string>
    </array>
```

Remove `--budget-dry-run` after inspecting `GET /status` and confirming the
planned eviction counts/bytes are as expected. Maintenance only runs in
persistent HTTP mode; the same flags are ignored by stdio and CLI commands.

## Linux Server persistence (`systemd` user service)

On Ubuntu, Debian, and similar distributions, a `systemd` user service is the
recommended setup for a Library owned by a regular user. It runs as that user,
stays up after SSH logout when linger is enabled, and starts automatically on
boot. The user unit manager does not read your shell's `PATH`, so set it
explicitly: `~/.local/bin` is where `uv tool install` writes executables, and
`/usr/local/bin` is where `git-annex` usually lives on Debian/Ubuntu.

Create `~/.config/systemd/user/annex-library-mcp.service`:

```ini
[Unit]
Description=Annex Library MCP server (persistent Streamable HTTP)

[Service]
Type=simple
EnvironmentFile=%h/.config/annex-library/env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/annex-library-mcp --transport http --library %h/Library --index %h/.cache/annex-library/index-v1.sqlite3
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

Create the environment file `~/.config/annex-library/env` with mode `600`:

```ini
ANNEX_LIBRARY_TOKEN=replace-with-a-long-random-token
# Optional overrides:
# ANNEX_LIBRARY_HOST=127.0.0.1
# ANNEX_LIBRARY_PORT=8765
# ANNEX_LIBRARY_HTTP_PATH=/mcp
# ANNEX_LIBRARY_STATELESS=1
```

The user unit manager does not provide system-level target ordering, so user
units intentionally omit `After=network-online.target` and
`Wants=network-online.target`; those lines belong only on the system unit under
`/etc/systemd/system/` below.

Then enable lingering and start the service:

```sh
mkdir -p ~/.config/annex-library ~/.config/systemd/user
chmod 600 ~/.config/annex-library/env

# Keep the user service alive after SSH logout and start it on boot:
sudo loginctl enable-linger "$USER"

systemctl --user daemon-reload
systemctl --user enable --now annex-library-mcp.service
systemctl --user status annex-library-mcp.service
journalctl --user -u annex-library-mcp.service -f
```

After editing the unit, run `systemctl --user daemon-reload` and
`systemctl --user restart annex-library-mcp.service`. After editing the
environment file, only the restart is needed. Disable lingering again with
`sudo loginctl disable-linger "$USER"`.

## Linux Server persistence (`systemd` system service)

On a dedicated or headless server, run the service from the system manager as a
dedicated account. Create `/etc/systemd/system/annex-library-mcp.service`:

```ini
[Unit]
Description=Annex Library MCP server (persistent Streamable HTTP)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=annex
Group=annex
WorkingDirectory=/home/annex
EnvironmentFile=/etc/annex-library/env
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/usr/local/bin/annex-library-mcp --transport http --library /srv/annex/Library --index /var/lib/annex-library/index-v1.sqlite3
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

The example assumes the dedicated `annex` user owns the Library and index
directory, and that `annex-library-mcp` is installed at
`/usr/local/bin/annex-library-mcp` (for example, symlink it from
`/home/annex/.local/bin/` if you installed it with `uv tool install` as that
user). `/etc/systemd/system` units do not inherit a login shell's `PATH`, so
`/usr/local/bin` must be on `PATH` for `git-annex`.

Create the environment file `/etc/annex-library/env` owned by root with mode
`600`; `systemd` reads it before dropping privileges, so the service user does
not need access to it:

```sh
sudo install -d -o annex -g annex /var/lib/annex-library
sudo install -d /etc/annex-library
sudo sh -c 'printf "%s\n" "ANNEX_LIBRARY_TOKEN=replace-with-a-long-random-token" > /etc/annex-library/env'
sudo chmod 600 /etc/annex-library/env
```

If you prefer to keep the token in a separate file for `--token-file` instead
of `EnvironmentFile`, add `--token-file /etc/annex-library/token` to
`ExecStart=` and make that file owned by `annex` with mode `600`, since the
service process reads it after dropping privileges.

Enable and manage the service:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now annex-library-mcp.service
sudo systemctl status annex-library-mcp.service
sudo journalctl -u annex-library-mcp.service -f
```

After editing the unit or environment file, run `sudo systemctl daemon-reload`
(unit changes only) and `sudo systemctl restart annex-library-mcp.service`.

## Serving multiple Libraries

Run one service per Library, each with its own `--library` path and a distinct
port. By default the SQLite index is isolated automatically per library root in
the user cache directory (`<name>-<sha256[:12]>.sqlite3`), so omitting
`--index` lets multiple Libraries coexist cleanly without sharing a cache file;
pass `--index` only when you want an explicit custom location. For example, on
Linux with `systemd` user units, `annex-library-mcp.service` can serve the main
Library on `8765` while `annex-library-mcp-research.service` serves a second
Library on `8766`:

```ini
[Unit]
Description=Annex Library MCP server (Research Library)

[Service]
Type=simple
EnvironmentFile=%h/.config/annex-library/research.env
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/annex-library-mcp --transport http --port 8766 --library %h/ResearchLibrary --index %h/.cache/annex-library/research-index-v1.sqlite3
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

Enable both units independently:

```sh
systemctl --user daemon-reload
systemctl --user enable --now annex-library-mcp.service annex-library-mcp-research.service
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8766/health
```

Clients use `http://127.0.0.1:8765/mcp` for the first Library and
`http://127.0.0.1:8766/mcp` for the second. On macOS, copy the LaunchAgent
plist to a second label (for example
`com.annex-library.mcp-research.plist`) with its own `Label`, `--port 8766`,
`--library`, `--index`, and log paths, then bootstrap that plist the same way.
Never point services for two *different* Library roots at the same index path;
give each Library its own `--index` and, if you use authentication, its own
token file or environment file. Multiple processes serving the *same* checkout
can share its index path; see the next section.

## Multi-process SQLite sharing and polling lag

Several processes can serve the **same** Library checkout at once, for example
a persistent HTTP `annex-library-mcp` server, one or more stdio
`annex-library-mcp` processes, and `annex-lib` CLI invocations. When they
resolve to the same index path (the default for a shared `--library` checkout),
they safely share the per-library SQLite index: writes serialize through the
cross-process file lock, SQLite runs in WAL mode, and index rebuilds take the
index write lock. The process that performs a write refreshes the index
immediately.

Visibility of writes in *other* processes differs by process type:

- **Long-running MCP servers** run a background refresh watchdog with a
  **2-second** polling interval (`poll_interval = 2.0` s) and serve their cached
  snapshot between polls. A write made through another MCP process, a CLI
  invocation, or `git pull` therefore appears immediately in the writing process
  and in subsequent CLI calls, but another running MCP server (for example HTTP
  vs. stdio) can lag by up to about 2 seconds until its next watchdog poll.
- **One-shot CLI invocations** (`annex-lib ...`) run with `watch=False` and call
  `ensure_fresh()` before querying, so they check for updated work on demand
  instead of waiting for a background poll.
- **With `--no-watch` or `ANNEX_LIBRARY_WATCH=0`**, an MCP server also runs with
  `watch=False`: there is no background watchdog thread, and `ensure_fresh()`
  performs the on-demand freshness check once at least
  `check_interval = 0.5` s has elapsed since the last check (queries within that
  window reuse the current snapshot).

For immediate cross-client read-after-write visibility, prefer routing clients
to one persistent HTTP server per checkout. Keep separate `--index` paths only
for *different* Library checkouts; never share one index path across two
different Library roots.
