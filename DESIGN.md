# Design

The Subsonic ListenBrainz Adapter connects scrobble sources to one or more
Subsonic/OpenSubsonic servers. It receives listens, matches them against the server library,
and writes each play with its original timestamp.

Serve mode is the default. Players and scrobblers submit listens to ListenBrainz- or
Maloja-compatible endpoints exposed by the adapter. Poll mode (`slb run` and `slb sync`) reads
listens from a ListenBrainz account instead. Both modes use the same SQLite ledger, matcher and
delivery code.

## Goals

- Prefer missing a match over scrobbling the wrong track.
- Deliver every matched listen to every enabled server.
- Keep delivery idempotent across restarts and retries.
- Keep all state in SQLite and run as one lightweight process.
- Work well with LMS and Navidrome, and fall back to generic Subsonic/OpenSubsonic behaviour.
- Run from Docker or Podman.

## Non-goals

- A web UI or dashboard.
- Reading the music server's database directly.
- Syncing plays from a server back to ListenBrainz.
- Per-server listen routing.
- Storing now-playing notifications. `playing_now` is accepted but ignored.

## Architecture

Three loops share the SQLite database:

```text
scrobblers / players ──► ingress (serve) ───┐
                                            ├──► listens ledger ──► matcher ──► deliveries
ListenBrainz account ──► poller (run/sync) ─┘                          ▲             │
                                                                       │             ▼
Subsonic server ──► library crawler ──► track index ───────────────────┘      Subsonic server
```

A few rules keep the loops independent:

- No loop calls another. A server outage does not stop ingestion, and a ListenBrainz outage
  does not stop delivery of the backlog.
- The ListenBrainz cursor advances when a listen is stored, even if delivery has not happened
  yet.
- Matching runs at delivery time, so a listen that arrives before a crawl can be retried later.
- Writes use short SQLite transactions. Delivery is at-least-once, with the local ledger
  preventing duplicate scrobbles.

## Database

All state is stored in one SQLite file in WAL mode with a busy timeout, foreign keys enabled
and explicit write transactions.

| Table | Contents |
|---|---|
| `listens` | Listen records, deduplicated by `identity`, with state and error reason |
| `deliveries` | Per `(listen, server)` outcome, matched song, confidence and attempt count |
| `track_index` | Per-server library metadata: recording/release MBIDs, title, artist, album, duration |
| `crawl_state` | Crawl cursor, last full/incremental crawl and last scan status |
| `ingest_state` | Backfill policy and cursor |
| `meta` | Schema version |

A listen is stored once and delivered separately to each enabled server. The `deliveries` row
is checked before scrobbling, so repeated attempts do not add duplicate plays even on servers
that do not deduplicate scrobbles themselves.

## Ingestion

### Serve mode

`slb` and `slb serve` run an HTTP ingress with the endpoints scrobblers use:

- ListenBrainz: `POST /1/submit-listens`, `GET /1/validate-token`,
  `GET /1/user/{user}/listens`, `GET /1/user/{user}/playing-now`,
  `GET /1/user/{user}/listen-count`.
- Maloja: `GET /apis/mlj_1/serverinfo`, `GET /apis/mlj_1/test`,
  `POST /apis/mlj_1/newscrobble`, `GET /apis/mlj_1/scrobbles`.
- Common: `GET /healthz`.

`single` and `import` submissions are stored; `playing_now` is accepted and ignored. Maloja
payloads are converted to the same listen format used by the rest of the pipeline. History
endpoints read from the `listens` table and return at most `ingress.history_limit` recent
items, which lets a scrobbler preload recent history without receiving the whole ledger.

The ingress confirms that a listen was stored, not that Subsonic delivery succeeded. A server
outage therefore does not make the scrobbler retry and submit the listen twice.

### Poll mode

`slb run` polls continuously and `slb sync` performs one pass. They read a ListenBrainz
account, re-read a short overlap window to catch late arrivals, and support a one-shot history
policy (`none`, `latest:N`, `all`, a date or a count). Failed passes and deliveries are retried
with exponential backoff. `slb sync --dry-run` matches and reports without writing delivery
rows or scrobbling.

## Library index

Indexed mode stores track metadata only, never audio. For each enabled server, the crawler pages
`search3` with an empty query: albums first for release MBIDs, then songs, joined locally by
album id. If the server does not support empty-query paging, the crawler falls back to
`getAlbumList2` followed by `getAlbum` for each release.

The index is updated in three ways:

- Polling `getScanStatus` and running an incremental pass on the `scanning: true -> false`
  edge.
- A periodic incremental pass over `getAlbumList2?type=newest`, bounded per run and resumable.
- A periodic full crawl that stamps `last_seen_at` and deletes rows not seen during the pass.

A full crawl is not started while the server reports a scan in progress. Tracks without a
release are found through the `search3` fallback and stored with no release MBID.

### Search-only mode

With `adapter.search_only = true`, the adapter does not crawl or build an index. Each pending
listen queries `search3` by title and passes the candidates to the same matcher. This reduces
server load and disk usage, at the cost of accuracy and one search request per listen. Existing
`track_index` and crawl state are left untouched.

## Matching

Matching tries identifiers in order and falls back to text when needed:

1. Recording MBID. This is an exact join against the index. Multiple copies of the same
   recording are narrowed by album name, then by lowest song id. A client-supplied MBID is
   used directly. An MBID from ListenBrainz's `mbid_mapping` is used only when the listen
   title or album agrees with the indexed track.
2. Release MBID plus title.
3. Artist, album and title, using folded text.
4. Artist and title, accepted only when there is exactly one candidate.

Folded text normalises case, accents and typographic punctuation. Ambiguous results are stored
as `unmatched` with reason `ambiguous` instead of being guessed. A missing candidate is stored
as `not_owned`. Unmatched listens are retried after the next crawl.

## Delivery and echo prevention

Matched listens are sent in batches with Subsonic `scrobble` and explicit millisecond
timestamps. Ordering does not matter, so backfill is safe. Each attempt updates the per-server
delivery row. With `adapter.log_only = true`, listens are matched and recorded as `logged` but
`scrobble` is not called; logged rows are final, so test listens are not replayed later.

To avoid writing back plays that a server exported to ListenBrainz:

- `exclude_sources` skips listens whose source fields match a server's own marker. The default
  comes from the detected flavour (`LMS` for LMS, `navidrome` for Navidrome). An explicit
  value, including an empty list, overrides it.
- The ledger echo check skips a listen when a delivered row for the same server has the same
  `(listened_at, recording_mbid)` and a different `identity`. This catches echoes whose
  identity changed through ListenBrainz metadata mapping.

When multiple servers of the same kind are used, the separate
[`listenbrainz-proxy`](https://github.com/GioF71/listenbrainz-proxy) project can rewrite the
origin marker per instance. Run one proxy per marker and point each server's ListenBrainz
endpoint at its own proxy (LMS: `listenbrainz-api-base-url = "http://proxy:8080";`, Navidrome:
`ND_LISTENBRAINZ_BASEURL=http://proxy:8080/1/`), then set each adapter server's
`exclude_sources` to that proxy's marker. `slb doctor` can probe a per-server `proxy_url` and
check that its `/healthz` marker matches the effective `exclude_sources`.

Keep a server's Last.fm export disabled if it also exports to ListenBrainz. ListenBrainz
deduplicates identical re-submissions; Last.fm does not.

## Configuration and diagnostics

Configuration precedence is CLI flag, environment, TOML file, then default. A config file
supplies structure and multiple `[[server]]` entries. Secrets can come from the environment or
from mounted files, and credentials are redacted from logs and `slb config show`.

The server flavour is read from the OpenSubsonic response root (`type`, `serverVersion`,
`openSubsonic`) and can be overridden with `kind`. `slb doctor` checks the configuration, state
directory, database, ListenBrainz or ingress, and each server's ping, capabilities, album list,
album MBIDs and `search3` behaviour.

## Failure handling

| Situation | Behaviour |
|---|---|
| Server unavailable | Ingestion continues; pending deliveries are sent after recovery |
| ListenBrainz unavailable | Ingress and delivery continue; poll mode retries with backoff |
| Process killed mid-batch | State is durable; redelivery is guarded by the ledger |
| Interrupted crawl | The previous index stays valid and the crawl resumes from its cursor |
| Stale or missing index | Matching uses live `search3` or waits for the next crawl |

SQLite uses WAL, `busy_timeout` and one writer at a time. A small per-row yield keeps a large
crawl from starving playback on slower servers.

## Security

- Ingress authentication uses a single token or API key. Request lines and query strings are
  not logged.
- Credentials are stored as secret values and redacted from logs and configuration output.
- TLS verification is enabled by default and can be disabled per server.
- Bind the ingress to localhost, a trusted LAN or a container network; the token is the only
  authentication.

## Tests

Tests run offline. HTTP clients use `httpx.MockTransport`, and pipeline tests use fake clients.
CI runs linting, formatting, strict mypy and pytest on Python 3.11 and 3.12.
