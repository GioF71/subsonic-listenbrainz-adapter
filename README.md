# Subsonic ListenBrainz Adapter

A small scrobble bridge for Subsonic/OpenSubsonic music servers. It receives listens that are
already being scrobbled elsewhere, matches each one to the right track in your library and
delivers it to one or more configured servers — [LMS](https://github.com/epoupon/lms) and
[Navidrome](https://github.com/navidrome/navidrome) are the primary targets.

The main use case is **serve mode** (the default): the adapter exposes ListenBrainz- and/or
Maloja-compatible HTTP endpoints. Scrobblers and players submit listens to it instead of (or in
addition to) ListenBrainz, and it immediately writes the plays to your Subsonic servers. It
matches conservatively: MusicBrainz recording IDs first, then release/title/artist metadata,
and records ambiguity as unmatched rather than guessing. A local SQLite ledger makes delivery
idempotent across restarts and retries.

If nothing pushes to the adapter, it can instead poll a [ListenBrainz](https://listenbrainz.org)
account directly with `slb run` (continuous) or `slb sync` (one-off).

## Ways to use it

### Push / serve mode (primary, default)

```text
Player or scrobbler ──► adapter :9078 ──► LMS / Navidrome
                         (ListenBrainz or Maloja API)
```

Run `slb` (or `slb serve`) and connect it in one of two ways:

1. **Point a scrobbler directly at the adapter.** Any player or scrobbler that supports a
   custom ListenBrainz or Maloja URL can submit to the adapter itself. Configure the adapter as
   the server URL and use the configured `ingress.token`.
2. **Add the adapter as a Client in an existing [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) setup.** Keep your existing
   clients and scrobbling flow, and add a new [ListenBrainz](https://foxxmd.github.io/multi-scrobbler/configuration/clients/listenbrainz/) or [Maloja](https://foxxmd.github.io/multi-scrobbler/configuration/clients/maloja/) **Client** pointing at the
   adapter (see [Multi-Scrobbler](#multi-scrobbler)). This is the easiest way to fit the adapter
   into an already-running [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) setup.

Both use the same ingress and delivery path; see
[Serve mode](#serve-mode-default-emulating-listenbrainz-or-maloja) for endpoints and
configuration.

### Run mode (alternative)

```text
ListenBrainz account ──► adapter (slb run / slb sync) ──► LMS / Navidrome
```

For autonomous operation without a pushing client, configure `[listenbrainz]` with an API
token and let the adapter pull listens from that account. `slb run` polls continuously using
`listenbrainz.poll_interval` and retries failed passes/deliveries with exponential backoff;
`slb sync` performs one pass (with `--dry-run`, `--refresh` and `--backfill` options). Run mode
reuses the same matching and delivery ledger, and needs no ingress port or pushing scrobbler.
The trade-off is polling latency plus an initial backfill policy (`latest:100` by default). See
[Run mode](#run-mode-alternative).

## Status

Configuration, both HTTP clients, the SQLite schema, `slb doctor`, `slb report`, continuous
`slb serve` (primary/default: HTTP ingress emulating ListenBrainz and/or Maloja), continuous
polling `slb run`, and one-shot `slb sync` (ingest, crawl, match, deliver) work. Planned tasks
and features are tracked in [`ROADMAP.md`](ROADMAP.md).

```console
$ slb doctor
config                     ok    environment only, 1 server(s)
state dir                  ok    data
database                   ok    data/slb.sqlite3 (schema 1)
listenbrainz               ok    token valid for gio
listenbrainz ids           ok    100 sampled — recording_mbid 97, track_mbid 95, release_mbid 97, artist_mbids 95
listenbrainz fields        ok    100 sampled — release_name 98, duration_ms 90, tracknumber 80
listenbrainz sources       ok    listenbrainz-mpd: 80 (100% mbid), multi-scrobbler: 20 (13% mbid)
server 'lms' ping          ok    https://music.example.com/lms/rest
server 'lms' flavour       ok    type lms, version 0.22.0, openSubsonic true, kind lms (detected), exclude_sources = [LMS] (default)
server 'lms' extensions    ok    apiKeyAuthentication, formPost
server 'lms' album list    ok    500 release(s) on the first page
server 'lms' album detail  ok    9 song(s), 9 with musicBrainzId
server 'lms' search3       ok    title-only: 20 hit(s); 'artist title': 0 hit(s) (confirms title-only matching)
```

## Install

Requires Python 3.11+.

```console
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/slb doctor
```

## Configuration

Environment only, one server (primary serve mode):

```console
export INGRESS_TOKEN=choose-a-secret
export SUBSONIC_URL=https://music.example.com/lms/rest
export SUBSONIC_API_KEY=...
slb serve
# or simply `slb`: serve is the default command
```

A config file is optional and can supply structure for several servers; secrets may stay in the
environment or in files. Precedence: **CLI flag > environment > file > default**. Generate a
commented starter with `slb config init` (or copy [`config.example.toml`](config.example.toml))
to `config.toml` (git-ignored) and edit.

```toml
state_dir = "data"
log_level = "INFO"

# Primary workflow: used by `slb serve` (also the default when running `slb`).
[ingress]
listen        = "0.0.0.0:9078"
protocol      = "listenbrainz"    # listenbrainz | maloja | both
history_limit = 5
token_file    = "/run/secrets/ingress_token"
username      = "slb"

# Optional alternative: used by `slb sync` and `slb run` (polling ListenBrainz).
# [listenbrainz]
# poll_interval = "5m"
# overlap       = "10m"
# backfill      = "latest:100"   # none | all | latest[:N] | N | YYYY-MM-DD
# token_file    = "/run/secrets/listenbrainz_token"

[adapter]
batch_size   = 50
max_attempts = 12
rate_limit   = 5
yield_time   = "10ms"          # pause per indexed row; 0 disables
log_only     = false           # log/match only; never call Subsonic scrobble
search_only  = false           # match by search3 only; no crawl, preserve index

[[server]]
name          = "lms"
enabled       = true              # set false to skip this server
url           = "https://music.example.com/lms/rest"
auth          = "apikey"          # apikey | token | password
api_key_file  = "/run/secrets/lms_key"
client_name   = "slb-adapter"
api_version   = "1.16.0"
verify_tls    = true
timeout       = "15s"
# Optional override; normally the flavour is detected from the OpenSubsonic response root.
# kind        = "lms"
# Derived from the flavour when absent (lms -> ["LMS"], navidrome -> ["navidrome"]).
# An explicit empty list disables exclusion.
# exclude_sources = ["LMS"]
```

The command selects the ingest path: `slb serve` (and bare `slb`) uses `[ingress]`, while
`slb sync` / `slb run` use `[listenbrainz]`. Both sections can live in the same config file.

Lookup order when `--config` is not given: `$SLB_CONFIG`, `/data/config.toml`, `./config.toml`,
`~/.config/slb/config.toml`.

### Environment variables

| Variable | Meaning |
|---|---|
| `INGRESS_TOKEN` | Token/API key required from scrobble submitters for `slb serve` |
| `INGRESS_LISTEN` | Ingress bind address, defaults to `127.0.0.1:9078` |
| `INGRESS_PROTOCOL` | `listenbrainz` (default), `maloja`, or `both` |
| `INGRESS_USERNAME` | Name returned by `/1/validate-token`, defaults to `slb` |
| `INGRESS_HISTORY_LIMIT` | Max recent listens returned by history endpoints, defaults to `5`; `0` disables |
| `SLB_LOG_ONLY` | `true` logs/matches listens without scrobbling to Subsonic (`adapter.log_only`) |
| `SLB_SEARCH_ONLY` | `true` matches with `search3` only, no crawl/index (`adapter.search_only`); index preserved |
| `SUBSONIC_URL` | Server base URL; `/rest` is appended when missing |
| `SUBSONIC_API_KEY` | API key (`apikey` auth, or the token secret for `token` auth) |
| `SUBSONIC_USERNAME` | Required for `token`/`password` auth |
| `SUBSONIC_PASSWORD` | Required for `password` auth |
| `SUBSONIC_CLIENT_NAME` | Defaults to `slb-adapter`; do not use `Symfonium` |
| `SUBSONIC_ENABLED` | Defaults to `true`; set `false` to disable the env-configured server |
| `SUBSONIC_VERIFY_TLS` | Defaults to `true` |
| `SUBSONIC_KIND` | Optional flavour override (`lms`, `navidrome`); usually detected from the response root |
| `SUBSONIC_PROXY_URL` | Optional `listenbrainz-proxy` base URL probed at `/healthz` by `slb doctor` |
| `SUBSONIC_EXCLUDE_SOURCES` | Comma-separated sources never written back (e.g. `LMS`); set empty to disable |
| `LISTENBRAINZ_TOKEN` | Optional poll-mode ListenBrainz token (overrides `listenbrainz.token`/`token_file`) |
| `LISTENBRAINZ_USER` | Optional; discovered via `/1/validate-token` when empty |
| `LISTENBRAINZ_URL` | Defaults to `https://api.listenbrainz.org` |
| `LISTENBRAINZ_POLL_INTERVAL` | Poll interval for `slb run`, defaults to `5m` |
| `LISTENBRAINZ_BACKFILL` | Initial history policy, defaults to `latest:100` |
| `STATE_DIR` | Where the SQLite file lives; defaults to `data` |
| `SLB_CONFIG`, `LOG_LEVEL` | Config path and log level |

The `SUBSONIC_*` variables describe a **single** server. With more than one `[[server]]` block
they are ignored — a single variable cannot identify which server it belongs to — so set
`api_key`/`api_key_file` per server in the file instead.

Each `[[server]]` accepts `enabled = true|false` (default `true`). Disabled servers are skipped
by `slb sync`, `slb serve`, `slb doctor` and `slb report`, and a disabled server's credentials
are not validated; at least one server must remain enabled.

Credentials are redacted from logs and from `slb config show`.

### ListenBrainz echo

`exclude_sources` stops the adapter from writing back listens the server produced itself. It is
derived from the server flavour when not configured — `lms` excludes `LMS`, `navidrome` excludes
`navidrome` — and `slb doctor` prints the detected `type`, `serverVersion` and every derived
default. That
lets you keep the server's own ListenBrainz export enabled — the usual way for playback inside
the server to reach ListenBrainz — while player-originated listens still arrive through this
adapter. Keep the server's **Last.fm** backend off in that setup: ListenBrainz dedupes the
identical re-submission, Last.fm does not.

## Commands

| Command | Purpose |
|---|---|
| `slb` / `slb serve` | **Primary/default:** serve the configured ListenBrainz/Maloja-compatible ingress and scrobble continuously |
| `slb run` | Autonomous alternative: continuous poll loop, every `listenbrainz.poll_interval`, fetch new listens, deliver, retry errors with backoff |
| `slb run --poll-interval DURATION` | Override the ListenBrainz poll interval for this run (e.g. `30s`, `5m`) |
| `slb sync` | One-off poll: read the newest listens, index the library if stale, scrobble the new ones |
| `slb sync --dry-run` | Same, but match and report only — no scrobbles, no delivery rows |
| `slb sync --refresh` | Force a full crawl even if the index is still fresh |
| `slb sync --backfill MODE` | Override the history policy for this run (`none`, `all`, `latest:N`, `N`, `YYYY-MM-DD`) |
| `slb doctor` | Probe config, database, configured ListenBrainz/ingress and every server, printing detected flavour and defaults; non-zero on failure |
| `slb config show` | Print the effective configuration with secrets redacted |
| `slb config init [--path PATH] [--force] [--stdout]` | Write a commented starter `config.toml` (mode `0600`; refuses to overwrite without `--force`) |
| `slb report` | Offline report from SQLite: matching tiers per server and `not_owned` vs `ambiguous` |

Running `slb` with no command is equivalent to `slb serve`. `slb run` uses
`listenbrainz.poll_interval` (or `--poll-interval`) between passes and `listenbrainz.overlap` to
re-read recent listens that arrive slightly out of order. Failed passes or deliveries are retried
with exponential backoff (5s up to the poll interval).

## Serve mode (default): emulating ListenBrainz or Maloja

`slb serve` (and bare `slb`) accepts scrobbles over HTTP instead of reading ListenBrainz. This is
the primary integration point for [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) and any client that can scrobble to a custom
ListenBrainz or Maloja URL. Incoming listens land in the same SQLite ledger and are matched and
delivered immediately to the configured Subsonic servers.

```toml
[ingress]
listen        = "0.0.0.0:9078"
protocol      = "both"              # listenbrainz | maloja | both
history_limit = 5                   # recent listens returned; 0 = accept only, no history
token         = "choose-a-secret"   # or INGRESS_TOKEN / token_file
username      = "slb"               # returned by /1/validate-token
```

Start it with:

```console
slb serve
# or simply: slb (serve is the default command)
```

Implemented endpoints:

| Protocol | Endpoints |
|---|---|
| ListenBrainz | `POST /1/submit-listens` (`single`, `import`, `playing_now` is accepted and ignored), `GET /1/validate-token`, `GET /1/user/{user}/listens`, `GET /1/user/{user}/playing-now`, `GET /1/user/{user}/listen-count` |
| Maloja | `GET /apis/mlj_1/serverinfo`, `GET /apis/mlj_1/test`, `POST /apis/mlj_1/newscrobble` (JSON, form or query), `GET /apis/mlj_1/scrobbles` |
| Both | `GET /healthz` |

History endpoints read the adapter's own stored listens, so [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/)'s startup preload and
duplicate check work instead of treating the first fetch as an error. They are capped to the most
recent `ingress.history_limit` listens (default `5`); set it to `0` to return no history and only
accept new scrobbles. `playing_now` is accepted but not queued, as in the rest of the design. The
token is required for submissions and is never logged.

Each successful delivery logs the matched track and target server, and the pass summary counts
scrobbles per Subsonic server (`delivered 3 scrobbles to Subsonic (lms 3)` means three
listen/server scrobbles were accepted by `lms`; with two enabled servers one listen produces two
deliveries). Excluded sources and ledger echoes also produce per-listen INFO lines in serve
mode, e.g. `skipped excluded source on 'navidrome': 'Title' by 'Artist' (sources: navidrome-proxy)`.

### [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/)

Configure one [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) **Client** pointing at the adapter. In an existing setup this is
an additive change: keep the clients you already have and add the adapter as another client;
[Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) will submit listens to it, and the adapter delivers them to the configured
Subsonic servers. The token must match `ingress.token`.

[ListenBrainz Client](https://foxxmd.github.io/multi-scrobbler/configuration/clients/listenbrainz/):

```console
LZ_ID=slb
LZ_NAME=Subsonic
LZ_URL=http://slb:9078
LZ_TOKEN=choose-a-secret
LZ_USER=slb
```

[Maloja Client](https://foxxmd.github.io/multi-scrobbler/configuration/clients/maloja/):

```console
MALOJA_ID=slb
MALOJA_NAME=Subsonic
MALOJA_URL=http://slb:9078
MALOJA_API_KEY=choose-a-secret
```

A server or player that supports a custom ListenBrainz URL can also point directly at the
adapter (`http://slb:9078`, with `/1/` depending on the client). Keep the ingress port on
localhost, a trusted LAN or a container network: the token is the only authentication.

### Log-only testing (existing scrobbler still active)

To try the adapter while your current scrobbling solution still writes to Subsonic, enable:

```toml
[adapter]
log_only = true
```

or set `SLB_LOG_ONLY=true`. Incoming scrobbles are accepted and logged immediately, matched
against the library, and recorded as `logged` deliveries; the Subsonic `scrobble` endpoint is
**never called**. Because test listens are not left pending, disabling `log_only` later does
not replay them into Subsonic. `slb doctor` shows `log_only` as enabled, and `slb report` shows
`logged` delivery counts.

### Incremental refresh

In indexed mode the adapter refreshes new music without a full crawl:

- `scan_poll_interval` (default `10m`) polls `getScanStatus`; the `scanning: true → false`
  edge triggers an incremental pass.
- `incremental_interval` (default `1h`) is the safety net if the scan edge is missed
  (or the server has no `getScanStatus`).
- The pass walks `getAlbumList2?type=newest` and stops at the first already-indexed/empty
  album, adding only new songs; a full crawl is never run while `scanning = true`.
- **Limitation:** there is no modified timestamp on albums, so modified/retagged albums and
  tracks added/removed inside an existing album are only repaired by the periodic full crawl
  (`crawl_interval`, default `168h`) or `slb sync --refresh`. Deletions also need the full
  crawl prune.

### Search-only matching (no library index)

To run without crawling/indexing (much lower server load and RAM/disk footprint, suitable for
low-power devices):

```toml
[adapter]
search_only = true
```

or set `SLB_SEARCH_ONLY=true`. Each pending listen queries `search3` by title and feeds the
returned candidates through the same deterministic matcher; ambiguity is still never guessed.
This is less accurate than indexing (LMS `search3` is title-only, song nodes carry no release
MBID, and results are capped) and makes one search request per pending listen, but it avoids
the full crawl and large in-memory index.

**Non-destructive:** search-only never crawls, clears, prunes or overwrites `track_index` /
crawl state. The existing SQLite index is preserved untouched and reused if you later switch
back to indexed mode while it is still fresh. In search-only mode `slb report` skips offline
index matching and reports stored delivery states; `slb doctor` shows `search_only` enabled.

### Run mode (alternative)

For autonomous operation without a pushing client:

```console
slb run    # continuous; polls ListenBrainz every listenbrainz.poll_interval
slb sync   # one-off pass
```

Run mode uses `[listenbrainz]` and requires `listenbrainz.token` (`LISTENBRAINZ_TOKEN`). It
matches the same ledger/index/matcher; the trade-off vs serve mode is poll latency.

### Instance identity (optional proxy)

Both LMS and Navidrome hardcode the origin string they send to ListenBrainz (`LMS` and
`navidrome`), so `exclude_sources` cannot tell two servers of the same kind apart. Per-instance
markers are provided by the separate
[`listenbrainz-proxy`](https://gitea.bustocastle.xyz/GioF71/listenbrainz-proxy) project: point
each server's ListenBrainz endpoint at its own proxy, then set `exclude_sources` to that
marker. Set the proxy base URL as `proxy_url` on the server and `slb doctor` will probe
`/healthz` and fail if the reported marker is not in the effective `exclude_sources`.

```toml
[[server]]
name        = "lms-shared"
proxy_url   = "http://proxy:8080"
exclude_sources = ["lms-shared"]
```

## How much history

`listenbrainz.backfill` decides what happens on the first run, once:

| Value | Effect |
|---|---|
| `latest:100` (default) | Import the 100 most recent listens, then only new ones |
| `none` | Import nothing historical; only listens from now on |
| `all` | Walk the entire history |
| `YYYY-MM-DD` | Everything since that date |

The choice is recorded in `ingest_state` and not repeated. A later `slb sync --backfill all`
continues from where the previous import stopped, so escalating is safe, and re-running a
policy that is already covered does nothing:

```
listens: fetched 100, new 100
backfill: latest:100, 100 imported (complete)
```

Note that a full backfill writes years of listens into the server's play counts, which feeds its
recommendations. `latest:100` is the cautious default for that reason.

## First run

```console
$ slb sync --dry-run
indexing server 'subsonic'…
  [  0.8s] 25 albums, 0 songs indexed
  [  1.6s] 60 albums, 0 songs indexed
  albums complete: 60
  [  2.4s] 60 albums, 441 songs indexed
  done: 60 albums, 540 songs (search3 strategy, 4 requests, 3.1s)
listens: fetched 100, new 100
library: indexed 540 songs from 60 albums (search3, 4 requests, 0.9s)
matched: artist+album+title 71, recording_mbid 22
unmatched: not_owned 7
scrobbled 0, failed 0
database: index holds 540 tracks, 100 stored listens (deliveries: none)
```

`--dry-run` matches and reports but writes no delivery rows and scrobbles nothing. Drop the flag
to deliver; the run then ends with `scrobbled 93, failed 0` and the `database:` line shows each
delivery state.

Progress lines are **time samples of cumulative counters**, not page totals — they are printed at
most every 2 s, so consecutive lines may differ by more or less than a page. `albums complete:`
is the exact album count, printed once when the album phase ends. Albums are paged first because
their response carries the release MBID that song nodes lack, so the song counter stays at `0`
until then.

The crawl only runs when the index is empty or older than `crawl_interval` (default `168h`), so a
normal sync of a large library is seconds, not minutes:

```
library: reused the existing index (199046 tracks, crawled 3.2h ago)
```

Use `slb sync --refresh` to force a crawl after adding music. A full crawl of 199 046 tracks
takes ~10 minutes and ~430 requests — the song phase dominates, because the server builds a full
song object (including a play-count query) per track.

The crawl pages `search3` with an empty query — one request per 500 items, so a few thousand
tracks take seconds. Servers that return nothing for an empty query fall back to
`getAlbumList2` + `getAlbum`, which takes minutes; `slb doctor` reports which path will be used.
Progress is printed every 2 seconds.

## Docker / Podman

Multi-platform images (`linux/amd64`, `linux/arm64/v8`, `linux/arm/v7`) are published to:

- [Docker Hub](https://hub.docker.com/r/giof71/subsonic-listenbrainz-adapter) as
  `giof71/subsonic-listenbrainz-adapter`
- [GitHub Container Registry](https://github.com/GioF71/subsonic-listenbrainz-adapter/pkgs/container/subsonic-listenbrainz-adapter)
  as `ghcr.io/giof71/subsonic-listenbrainz-adapter`

Both registries carry the same tags. GitHub Actions publishes them when a `v*` tag is pushed;
the workflow can also be dispatched manually with an explicit tag.

```console
podman pull giof71/subsonic-listenbrainz-adapter:latest
# or: podman pull ghcr.io/giof71/subsonic-listenbrainz-adapter:latest
```

The examples below use the Docker Hub name; substitute
`ghcr.io/giof71/subsonic-listenbrainz-adapter` to pull from GHCR instead.
Build locally instead with:

```console
podman build -t giof71/subsonic-listenbrainz-adapter:latest .
# or: docker build -t giof71/subsonic-listenbrainz-adapter:latest .
```

Mount a state directory at `/data` containing the SQLite database and, optionally,
`config.toml`. The image reads `/data/config.toml` automatically; `state_dir = "data"`
resolves inside the mounted volume.

Default command (serve mode, expose the ingress port):

```console
podman run --rm -p 9078:9078 \
  -v ./data:/data:Z \
  -v ./config.toml:/data/config.toml:ro,Z \
  giof71/subsonic-listenbrainz-adapter:latest
```

With no command the container starts `serve` (the same CLI default as bare `slb`); pass
`doctor`, `run`, `sync`, `report`, etc. as the container command to override it. An alternative
to mounting `config.toml` is to supply the documented
environment variables (`.env.example`) with `-e` or `--env-file`.

One-off poll or diagnostics:

```console
podman run --rm \
  -v ./data:/data:Z \
  -v ./config.toml:/data/config.toml:ro,Z \
  giof71/subsonic-listenbrainz-adapter:latest sync

podman run --rm \
  -v ./data:/data:Z \
  -v ./config.toml:/data/config.toml:ro,Z \
  giof71/subsonic-listenbrainz-adapter:latest doctor
```

Compose examples are included:

- [`compose.env.yaml`](compose.env.yaml): configure everything with environment variables
  (`.env.example` is the template); starts a long-running `serve` service with a named
  `/data` volume and publishes port `9078`.
- [`compose.config.yaml`](compose.config.yaml): mount `./config.toml` read-only at
  `/data/config.toml` and `./data` at `/data`; configure `[ingress]` with
  `listen = "0.0.0.0:9078"` in the config. It runs as `${SLB_UID:-1000}:${SLB_GID:-1000}`
  so database files in `./data` get your host ownership; ensure `./data` is writable by
  that user (and `config.toml` readable).

```console
podman compose -f compose.env.yaml up -d
podman compose -f compose.config.yaml up -d
```

On SELinux hosts (Podman) append `:Z` to the bind mounts, for example
`./config.toml:/data/config.toml:ro,Z`.

## Debugging (VS Code)

`.vscode/launch.json` provides run/debug targets with `slb serve` first (primary/default),
followed by `slb run`, `slb sync` (and its `--dry-run`), `slb doctor`, `slb config show`,
`slb report`, the test suite and the current file. Every target uses the project's virtualenv
and the `config.toml` in the workspace root (auto-discovered):

```console
cp config.example.toml config.toml    # then fill in; config.toml is git-ignored
```

The same configuration works from a shell:

```console
.venv/bin/slb doctor
```

Environment variables remain available as an optional alternative; see `.env.example`.

## Development

CI (`.github/workflows/ci.yml`) runs `ruff check src tests`, `ruff format --check src tests`,
strict `mypy src/slb` and `pytest -q` on Python 3.11 and 3.12 for pushes and pull requests.
Locally:

```console
.venv/bin/pytest
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/mypy src/slb
```

Tests are offline: HTTP is exercised through `httpx.MockTransport`.

## Licence

MIT.
