# Subsonic ListenBrainz Adapter

A small scrobble bridge for Subsonic/OpenSubsonic music servers such as LMS and Navidrome.
It receives listens from scrobblers or from a ListenBrainz account, matches each one to a
track in your library, and writes the play to one or more servers with the original timestamp.

The default command is `slb serve`. It exposes ListenBrainz- and Maloja-compatible HTTP
endpoints for scrobblers and players, then matches and delivers incoming listens. A local
SQLite database keeps the listen history and per-server delivery state, so restarts and retries
do not create duplicate scrobbles. Matching uses MusicBrainz IDs first and falls back to
release, title, artist and album metadata; ambiguous listens are left unmatched.

If nothing pushes to the adapter, `slb run` can poll a [ListenBrainz](https://listenbrainz.org)
account continuously, and `slb sync` can run a single pass.

## Usage modes

### Serve mode (default)

```text
Player or scrobbler ──► adapter :9078 ──► LMS / Navidrome
                         (ListenBrainz or Maloja API)
```

Run `slb` or `slb serve`, then connect a client in one of two ways:

1. Point a player or scrobbler that supports a custom ListenBrainz or Maloja URL at the
   adapter, using the configured `ingress.token`.
2. Add the adapter as a ListenBrainz or Maloja Client in an existing
   [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) setup. Existing clients keep
   working and the adapter appears as an additional destination.

See [Serve mode](#serve-mode-default-emulating-listenbrainz-or-maloja) for endpoints and
configuration.

### Poll mode

```text
ListenBrainz account ──► adapter (slb run / slb sync) ──► LMS / Navidrome
```

Configure `[listenbrainz]` with an API token to pull listens from an account. `slb run` polls
continuously using `listenbrainz.poll_interval` and retries failed passes or deliveries with
exponential backoff. `slb sync` runs one pass and accepts `--dry-run`, `--refresh` and
`--backfill`. Poll mode uses the same matcher and delivery ledger. Its main trade-off is poll
latency, plus the initial history backfill policy (`latest:100` by default).

## Status

Serve mode, poll mode, library indexing, matching, delivery, `slb doctor`, `slb report` and
configuration commands are implemented. Planned work is listed in [`ROADMAP.md`](ROADMAP.md).

```console
$ slb doctor
config                     ok    environment only, 1 server(s)
state dir                  ok    data
database                   ok    data/slb.sqlite3 (schema 7)
listenbrainz               ok    token valid for gio
listenbrainz ids           ok    100 sampled: recording_mbid 97, track_mbid 95, release_mbid 97, artist_mbids 95
listenbrainz fields        ok    100 sampled: release_name 98, duration_ms 90, tracknumber 80
listenbrainz sources       ok    listenbrainz-mpd: 80 (100% mbid), multi-scrobbler: 20 (13% mbid)
server 'lms' ping          ok    https://music.example.com/lms/rest
server 'lms' flavour       ok    type lms, version 3.84.0, openSubsonic true, kind lms (detected), exclude_sources = [LMS] (default)
server 'lms' extensions    ok    apiKeyAuthentication, formPost
server 'lms' album list    ok    500 release(s) on the first page
server 'lms' album detail  ok    9 song(s), 9 with musicBrainzId
server 'lms' search3       ok    title-only: 20 hit(s); 'artist title': 0 hit(s) (confirms title-only matching)
```

## Install

Requires Python 3.11+.

From [PyPI](https://pypi.org/project/subsonic-listenbrainz-adapter/):

```console
python3 -m venv .venv
.venv/bin/pip install subsonic-listenbrainz-adapter
.venv/bin/slb --version
```

For development from a source checkout:

```console
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/slb doctor
```

## Configuration

Environment variables are enough for one server in serve mode:

```console
export INGRESS_TOKEN=choose-a-secret
export SUBSONIC_URL=https://music.example.com/lms/rest
export SUBSONIC_API_KEY=...
slb serve
```

`slb` without a command runs `serve` as well.

A TOML file is optional and is useful for multiple servers or for keeping non-secret settings
in one place. Secrets can stay in the environment or in mounted files. Precedence is CLI flag,
then environment, then file, then default. Generate a starter file with `slb config init`, or
copy [`config.example.toml`](config.example.toml) to `config.toml` (git-ignored) and edit it.

```toml
state_dir = "data"
log_level = "INFO"

# Used by `slb serve` (also the default when running `slb`).
[ingress]
listen        = "0.0.0.0:9078"
protocol      = "listenbrainz"    # listenbrainz | maloja | both
history_limit = 5
token_file    = "/run/secrets/ingress_token"
username      = "slb"

# Used by `slb sync` and `slb run` (polling ListenBrainz).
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
log_only     = false           # log/match only; do not call Subsonic scrobble
search_only  = false           # match by search3 only; keep the library index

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
# Optional override; normally detected from the OpenSubsonic response root.
# kind        = "lms"
# Derived from the flavour when absent (lms -> ["LMS"], navidrome -> ["navidrome"]).
# An explicit empty list disables exclusion.
# exclude_sources = ["LMS"]
```

`slb serve` uses `[ingress]`, while `slb sync` and `slb run` use `[listenbrainz]`. Both
sections can be present in the same file.

Without `--config`, configuration is looked up in this order: `$SLB_CONFIG`,
`/data/config.toml`, `./config.toml`, `~/.config/slb/config.toml`.

### Environment variables

| Variable | Meaning |
|---|---|
| `INGRESS_TOKEN` | Token/API key required from submitters for `slb serve` |
| `INGRESS_LISTEN` | Ingress bind address, defaults to `127.0.0.1:9078` |
| `INGRESS_PROTOCOL` | `listenbrainz` (default), `maloja`, or `both` |
| `INGRESS_USERNAME` | Name returned by `/1/validate-token`, defaults to `slb` |
| `INGRESS_HISTORY_LIMIT` | Max recent listens returned by history endpoints, defaults to `5`; `0` disables |
| `SLB_LOG_ONLY` | `true` logs and matches listens without scrobbling to Subsonic (`adapter.log_only`) |
| `SLB_SEARCH_ONLY` | `true` matches with `search3` only, without crawling or indexing (`adapter.search_only`) |
| `SUBSONIC_URL` | Server base URL; `/rest` is appended when missing |
| `SUBSONIC_API_KEY` | API key (`apikey` auth, or the token secret for `token` auth) |
| `SUBSONIC_USERNAME` | Required for `token`/`password` auth |
| `SUBSONIC_PASSWORD` | Required for `password` auth |
| `SUBSONIC_CLIENT_NAME` | Defaults to `slb-adapter`; do not use `Symfonium` |
| `SUBSONIC_ENABLED` | Defaults to `true`; set `false` to disable the env-configured server |
| `SUBSONIC_VERIFY_TLS` | Defaults to `true` |
| `SUBSONIC_KIND` | Optional flavour override (`lms`, `navidrome`); usually detected from the response root |
| `SUBSONIC_PROXY_URL` | Optional [`listenbrainz-proxy`](https://github.com/GioF71/listenbrainz-proxy) base URL probed at `/healthz` by `slb doctor` |
| `SUBSONIC_EXCLUDE_SOURCES` | Comma-separated sources never written back (e.g. `LMS`, or a proxy marker); set empty to disable |
| `LISTENBRAINZ_TOKEN` | Optional poll-mode ListenBrainz token (overrides `listenbrainz.token`/`token_file`) |
| `LISTENBRAINZ_USER` | Optional; discovered via `/1/validate-token` when empty |
| `LISTENBRAINZ_URL` | Defaults to `https://api.listenbrainz.org` |
| `LISTENBRAINZ_POLL_INTERVAL` | Poll interval for `slb run`, defaults to `5m` |
| `LISTENBRAINZ_BACKFILL` | Initial history policy, defaults to `latest:100` |
| `STATE_DIR` | Where the SQLite file lives; defaults to `data` |
| `SLB_CONFIG`, `LOG_LEVEL` | Config path and log level |

The `SUBSONIC_*` variables describe one server. When the file contains more than one
`[[server]]` block they are ignored, because a single set of variables cannot identify which
server it applies to. Set `api_key`/`api_key_file` per server in the file instead.

Each `[[server]]` accepts `enabled = true|false` (default `true`). Disabled servers are skipped
by `slb sync`, `slb serve`, `slb doctor` and `slb report`, and their credentials are not
validated. At least one server must remain enabled.

Credentials are redacted from logs and from `slb config show`.

### ListenBrainz echo

`exclude_sources` prevents the adapter from writing back listens that a server produced itself.
When not configured, it is derived from the detected server flavour: `lms` excludes `LMS` and
`navidrome` excludes `navidrome`. `slb doctor` prints the detected `type`, `serverVersion` and
any derived default.

This lets you keep a server's own ListenBrainz export enabled while player listens arrive
through the adapter. Keep the server's Last.fm export off in that setup: ListenBrainz
deduplicates identical re-submissions, while Last.fm does not. When several servers of the
same kind are configured, give each instance its own marker with
[`listenbrainz-proxy`](#instance-identity-and-per-server-exclusions-optional-proxy).

## Commands

| Command | Purpose |
|---|---|
| `slb` / `slb serve` | Serve the ListenBrainz/Maloja ingress and scrobble continuously (default) |
| `slb run` | Poll ListenBrainz continuously, deliver new listens and retry errors with backoff |
| `slb run --poll-interval DURATION` | Override the ListenBrainz poll interval for this run (e.g. `30s`, `5m`) |
| `slb sync` | One-off poll: read new listens, index the library if stale, scrobble them |
| `slb sync --dry-run` | Match and report without scrobbling or writing delivery rows |
| `slb sync --refresh` | Force a full crawl even if the index is still fresh |
| `slb sync --backfill MODE` | Override the history policy for this run (`none`, `all`, `latest:N`, `N`, `YYYY-MM-DD`) |
| `slb doctor` | Probe config, database, ListenBrainz/ingress and every server; exits non-zero on failure |
| `slb config show` | Print the effective configuration with secrets redacted |
| `slb config init [--path PATH] [--force] [--stdout]` | Write a commented starter `config.toml` (mode `0600`; refuses to overwrite without `--force`) |
| `slb report` | Offline report from SQLite: matching tiers per server and `not_owned` vs `ambiguous` |

`slb run` uses `listenbrainz.poll_interval` (or `--poll-interval`) between passes and
`listenbrainz.overlap` to re-read recent listens that arrive slightly out of order. Failed
passes and deliveries are retried with exponential backoff (5s up to the poll interval).

## Serve mode (default): emulating ListenBrainz or Maloja

`slb serve` accepts scrobbles over HTTP. Incoming listens are stored in the same SQLite ledger
and matched and delivered to the configured Subsonic servers.

```toml
[ingress]
listen        = "0.0.0.0:9078"
protocol      = "both"              # listenbrainz | maloja | both
history_limit = 5                   # recent listens returned; 0 = accept only, no history
token         = "choose-a-secret"   # or INGRESS_TOKEN / token_file
username      = "slb"               # returned by /1/validate-token
```

```console
slb serve
```

Implemented endpoints:

| Protocol | Endpoints |
|---|---|
| ListenBrainz | `POST /1/submit-listens` (`single`, `import`, `playing_now` is accepted and ignored), `GET /1/validate-token`, `GET /1/user/{user}/listens`, `GET /1/user/{user}/playing-now`, `GET /1/user/{user}/listen-count` |
| Maloja | `GET /apis/mlj_1/serverinfo`, `GET /apis/mlj_1/test`, `POST /apis/mlj_1/newscrobble` (JSON, form or query), `GET /apis/mlj_1/scrobbles` |
| Both | `GET /healthz` |

History endpoints read from the adapter's stored listens, so a scrobbler's startup preload and
duplicate check work as expected. They return at most the most recent `ingress.history_limit`
listens (default `5`); set it to `0` to return no history and only accept new scrobbles.
`playing_now` is accepted but not queued. The token is required for submissions and is never
logged.

Successful deliveries are logged with the matched track and target server. Pass summaries
count scrobbles per Subsonic server: `delivered 3 scrobbles to Subsonic (lms 3)` means three
listen/server scrobbles were accepted by `lms`. With two enabled servers, one listen produces
two deliveries. Excluded sources and ledger echoes also log an INFO line per listen, for
example `skipped excluded source on 'navidrome': 'Title' by 'Artist' (sources: navidrome-proxy)`.

### [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/)

Add one [Multi-Scrobbler](https://foxxmd.github.io/multi-scrobbler/) Client pointing at the
adapter. In an existing setup, keep the clients you already have and add the adapter as another
client. The token must match `ingress.token`.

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

A player that supports a custom ListenBrainz URL can also point directly at the adapter
(`http://slb:9078`, with `/1/` depending on the client). Keep the ingress port on localhost, a
trusted LAN or a container network, since the token is the only authentication.

### Log-only testing

To try the adapter while an existing scrobbler still writes to Subsonic:

```toml
[adapter]
log_only = true
```

or set `SLB_LOG_ONLY=true`. Incoming scrobbles are logged and matched, and deliveries are
recorded as `logged`; the Subsonic `scrobble` endpoint is not called. Because test listens are
not left pending, turning `log_only` off later does not replay them into Subsonic. `slb doctor`
shows `log_only` as enabled, and `slb report` includes `logged` delivery counts.

### Incremental refresh

In indexed mode the adapter can pick up new music without a full crawl:

- `scan_poll_interval` (default `10m`) polls `getScanStatus`. A `scanning: true -> false` edge
  starts an incremental pass.
- `incremental_interval` (default `1h`) runs the pass periodically if the scan edge was missed
  or the server has no `getScanStatus`.
- The pass walks `getAlbumList2?type=newest` until it reaches an already-indexed or empty
  album, adding new songs only. A full crawl is not started while `scanning = true`.
- Albums have no modified timestamp, so modified or retagged albums and tracks added or removed
  inside an existing album are handled by the periodic full crawl (`crawl_interval`, default
  `168h`) or `slb sync --refresh`. Deletions are pruned by the full crawl as well.

### Search-only matching

To run without crawling or indexing:

```toml
[adapter]
search_only = true
```

or set `SLB_SEARCH_ONLY=true`. Each pending listen queries `search3` by title and sends the
results through the same matcher. This uses less disk and RAM and avoids a full crawl, but it
is less accurate (LMS `search3` is title-only, song nodes have no release MBID, and results
are capped) and makes one search request per pending listen.

Search-only mode does not modify `track_index` or crawl state. An existing index is preserved
and reused if you switch back to indexed mode while it is still fresh. In this mode
`slb report` skips offline index matching and reports stored delivery states, and `slb doctor`
shows `search_only` enabled.

### Instance identity and per-server exclusions (optional proxy)

LMS and Navidrome hardcode the origin string they send to ListenBrainz (`LMS` and
`navidrome`), so `exclude_sources` cannot distinguish two servers of the same kind. Use
[`listenbrainz-proxy`](https://github.com/GioF71/listenbrainz-proxy) to give each server
instance its own marker: the proxy is a transparent reverse proxy that sets
`additional_info.listening_from` on submitted listens and passes everything else through
unchanged, including `Authorization` headers, `playing_now` payloads and non-submit endpoints.

Published images: `giof71/listenbrainz-proxy` on
[Docker Hub](https://hub.docker.com/r/giof71/listenbrainz-proxy) and
`ghcr.io/giof71/listenbrainz-proxy` on GHCR, with `linux/amd64`, `linux/arm64/v8` and
`linux/arm/v7` images.

Run one proxy per marker, for example:

```console
docker run -d \
  --name listenbrainz-proxy-lms \
  --restart unless-stopped \
  -p 8080:8080 \
  -e LISTENBRAINZ_PROXY_MARKER=lms-shared \
  -e LISTENBRAINZ_PROXY_UPSTREAM_TOKEN=... \
  giof71/listenbrainz-proxy:latest
```

Then point that server's ListenBrainz endpoint at the proxy and configure the adapter server with
the same marker in `exclude_sources`:

```ini
# LMS (lms.conf): LMS appends /1/... itself
listenbrainz-api-base-url = "http://proxy:8080";
```

```console
# Navidrome: include /1/ because Navidrome path.Join()s endpoints onto the base URL
ND_LISTENBRAINZ_BASEURL=http://proxy:8080/1/
```

```toml
[[server]]
name            = "lms-shared"
proxy_url       = "http://proxy:8080"
exclude_sources = ["lms-shared"]
```

The marker matches `exclude_sources` case-insensitively, so the adapter skips only listens
produced by that server instance. `proxy_url` is optional; when set, `slb doctor` probes
`/healthz` and fails if the reported marker does not match the server's effective
`exclude_sources`. Repeat the proxy service with a different marker and port for each
same-kind server (on a shared Compose network, servers can reach it at
`http://listenbrainz-proxy:8080` without publishing a host port).

By default the server's `Authorization` header is forwarded upstream; set
`LISTENBRAINZ_PROXY_UPSTREAM_TOKEN` to have the proxy send its own token instead.
`LISTENBRAINZ_PROXY_UPSTREAM_URL` can target a ListenBrainz-compatible endpoint such as
Multi-Scrobbler instead of `https://api.listenbrainz.org`. Keep the proxy on localhost, a
trusted LAN or a container network, since it sees the upstream token.

## History backfill

`listenbrainz.backfill` controls what happens on the first run, once:

| Value | Effect |
|---|---|
| `latest:100` (default) | Import the 100 most recent listens, then only new ones |
| `none` | Import nothing historical; only listens from now on |
| `all` | Walk the entire history |
| `YYYY-MM-DD` | Everything since that date |

The chosen policy is stored in `ingest_state` and not repeated. A later
`slb sync --backfill all` continues from where the previous import stopped, so a deeper policy
picks up the remaining history. Re-running a policy that is already covered does nothing:

```
listens: fetched 100, new 100
backfill: latest:100, 100 imported (complete)
```

A full backfill writes years of listens into the server's play counts, which affects its
recommendations. That is why `latest:100` is the default.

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

`--dry-run` matches and reports without writing delivery rows or scrobbling. Without the flag,
the run ends with `scrobbled 93, failed 0` and the `database:` line shows each delivery state.

Progress lines are time samples of cumulative counters, printed at most every 2 seconds, so
consecutive lines may differ by more or less than one page. `albums complete:` is the final
album count, printed once when the album phase ends. Albums are paged before songs because
their response contains the release MBID that song nodes lack, so the song counter stays at
`0` until the album phase finishes.

A crawl runs only when the index is empty or older than `crawl_interval` (default `168h`), so
a normal sync with an existing index is quick:

```
library: reused the existing index (199046 tracks, crawled 3.2h ago)
```

Use `slb sync --refresh` to force a crawl after adding music. A full crawl of about 200k tracks
takes around 10 minutes and 430 requests; most of the time is spent in the song phase, because
the server builds a full song object for each track.

The crawl pages `search3` with an empty query, one request per 500 items. Servers that return
nothing for an empty query fall back to `getAlbumList2` followed by `getAlbum`, which takes
longer. `slb doctor` reports which path will be used.

## Docker / Podman

Multi-platform images (`linux/amd64`, `linux/arm64/v8`, `linux/arm/v7`) are published to:

- [Docker Hub](https://hub.docker.com/r/giof71/subsonic-listenbrainz-adapter) as
  `giof71/subsonic-listenbrainz-adapter`
- [GitHub Container Registry](https://github.com/GioF71/subsonic-listenbrainz-adapter/pkgs/container/subsonic-listenbrainz-adapter)
  as `ghcr.io/giof71/subsonic-listenbrainz-adapter`

Both registries carry the same tags. GitHub Actions publishes them when a `v*` tag is pushed;
the workflow can also be run manually with an explicit tag.

```console
podman pull giof71/subsonic-listenbrainz-adapter:latest
# or: podman pull ghcr.io/giof71/subsonic-listenbrainz-adapter:latest
```

The examples below use the Docker Hub name. Substitute
`ghcr.io/giof71/subsonic-listenbrainz-adapter` to use GHCR.

To build locally:

```console
podman build -t giof71/subsonic-listenbrainz-adapter:latest .
# or: docker build -t giof71/subsonic-listenbrainz-adapter:latest .
```

Mount a state directory at `/data` containing the SQLite database and, optionally,
`config.toml`. The image reads `/data/config.toml` automatically; `state_dir = "data"`
resolves inside the mounted volume.

Start serve mode:

```console
podman run --rm -p 9078:9078 \
  -v ./data:/data:Z \
  -v ./config.toml:/data/config.toml:ro,Z \
  giof71/subsonic-listenbrainz-adapter:latest
```

With no command the container starts `serve`, the same default as the `slb` CLI. Pass `doctor`,
`run`, `sync`, `report` and so on as the container command to override it. Instead of mounting
`config.toml`, you can pass the variables from `.env.example` with `-e` or `--env-file`.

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
  so database files in `./data` get your host ownership. Make sure `./data` is writable by
  that user and `config.toml` is readable.

```console
podman compose -f compose.env.yaml up -d
podman compose -f compose.config.yaml up -d
```

On SELinux hosts with Podman, append `:Z` to the bind mounts, for example
`./config.toml:/data/config.toml:ro,Z`.

## Debugging (VS Code)

`.vscode/launch.json` provides run and debug targets for `slb serve` (first), `slb run`,
`slb sync` (and `--dry-run`), `slb doctor`, `slb config show`, `slb report`, the test suite and
the current file. Every target uses the project virtualenv and the `config.toml` in the
workspace root (auto-discovered):

```console
cp config.example.toml config.toml    # then fill in; config.toml is git-ignored
```

The same configuration works from a shell:

```console
.venv/bin/slb doctor
```

Environment variables remain available as an alternative; see `.env.example`.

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

Tests are offline. HTTP is exercised through `httpx.MockTransport`.

## Licence

MIT.
