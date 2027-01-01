# Design

The Subsonic ListenBrainz Adapter is a small bridge between scrobble sources and one or more
Subsonic/OpenSubsonic music servers. It accepts listens, matches each one against the server's
library, and writes the play back with the original timestamp.

The primary deployment is **serve mode**: scrobblers and players submit listens to the adapter
through ListenBrainz- or Maloja-compatible HTTP endpoints. The adapter can also poll a
ListenBrainz account directly in `run` and `sync` modes. Both paths share the same ledger,
matcher and delivery pipeline.

## Goals

- Match conservatively: a wrong scrobble is worse than a miss.
- Deliver every matched listen to every enabled server.
- Keep delivery idempotent across restarts and retries.
- Use SQLite for all state and run as a single lightweight process.
- Support LMS and Navidrome first, with generic Subsonic/OpenSubsonic behaviour elsewhere.
- Run from Docker or Podman.

## Non-goals

- A web UI or dashboard.
- Reading the music server's database directly.
- Bidirectional sync from server to ListenBrainz.
- Per-server listen routing.
- Queuing now-playing notifications (`playing_now` is accepted but not stored).

## Architecture

Three independent loops share only the SQLite database:

```text
scrobblers / players ──► ingress (serve) ──┐
                                            ├──► listens ledger ──► matcher ──► deliveries
ListenBrainz account ──► poller (run/sync) ─┘                                  │
                                                                               ▼
Subsonic server ◄──────────────── library crawler ──► track index        Subsonic server
```

Design rules:

- No loop calls another. A server outage cannot stall ingestion; a ListenBrainz outage cannot
  stall delivery of the backlog.
- The ListenBrainz cursor advances on ingest success, not delivery success.
- Matching happens at delivery time, so a listen that arrives before a crawl remains retryable.
- State changes happen in short SQLite transactions. Delivery is at-least-once and guarded by
  the local ledger.

## State

All state lives in one SQLite file in WAL mode with a busy timeout, foreign keys enabled and
short explicit write transactions.

| Table | Purpose |
|---|---|
| `listens` | Canonical listen records, deduplicated by `identity`, with state and error reason |
| `deliveries` | Per `(listen, server)` outcome, matched song, confidence and attempt count |
| `track_index` | Per-server library metadata: recording/release MBIDs, title, artist, album, duration |
| `crawl_state` | Crawl cursor, last full/incremental crawl and last scan status |
| `ingest_state` | One-shot backfill policy and cursor |
| `meta` | Schema version |

A listen is stored once and delivered independently to each enabled server. The `deliveries`
row is the authoritative guard against duplicate scrobbles, including on servers that do not
deduplicate repeated scrobbles themselves.

## Ingestion

### Serve mode (primary)

`slb` and `slb serve` expose an HTTP ingress implementing the surface scrobblers use:

- **ListenBrainz:** `POST /1/submit-listens`, `GET /1/validate-token`,
  `GET /1/user/{user}/listens`, `GET /1/user/{user}/playing-now`,
  `GET /1/user/{user}/listen-count`.
- **Maloja:** `GET /apis/mlj_1/serverinfo`, `GET /apis/mlj_1/test`,
  `POST /apis/mlj_1/newscrobble`, `GET /apis/mlj_1/scrobbles`.
- **Common:** `GET /healthz`.

`single` and `import` submissions are stored; `playing_now` is accepted and ignored. Maloja
payloads are normalised into the same canonical listen representation. History endpoints read
from the adapter's ledger and are capped by `ingress.history_limit`, so a scrobbler's startup
preload works without flooding old listens back.

The ingress acknowledges storage, not delivery to Subsonic. A server outage does not cause the
scrobbler to retry and duplicate the listen.

### Poll mode

`slb run` polls continuously; `slb sync` performs one pass. Both read a ListenBrainz account,
re-read a small overlap window to catch late arrivals, and support a one-shot history policy
(`none`, `latest:N`, `all`, a date or a count). Failed passes and deliveries are retried with
exponential backoff. `slb sync --dry-run` matches and reports without writing deliveries or
scrobbling.

## Library index

Indexed mode stores metadata only — never audio. For each enabled server the crawler pages
`search3` with an empty query: albums first for release MBIDs, then songs, joined locally by
album id. If the server does not support empty-query paging, it falls back to
`getAlbumList2` followed by `getAlbum` per release.

The index is refreshed by:

- polling `getScanStatus` and acting on the `scanning: true -> false` edge;
- a periodic incremental pass over `getAlbumList2?type=newest`, bounded per tick and resumable;
- a periodic full crawl that stamps `last_seen_at` and prunes rows not seen in the pass.

A full crawl is never started while the server reports a scan in progress. Tracks attached to
no release are discovered through the `search3` fallback and indexed with no release MBID.

### Search-only mode

With `adapter.search_only = true`, the adapter skips crawling and indexing. Each pending listen
queries `search3` by title and passes the candidates through the same matcher. This lowers
server load and disk usage at the cost of accuracy and one search request per listen. It is
strictly non-destructive: an existing `track_index` and crawl state are preserved untouched.

## Matching

Matching uses the strongest identifier available and falls through to text when needed:

1. **Recording MBID** — exact join against the index. Duplicate copies of the same recording
   are resolved by album name, then deterministically by lowest song id. An MBID supplied by
   the client is trusted directly; an MBID inferred by ListenBrainz's `mbid_mapping` requires
   the listen title or album to agree with the indexed track.
2. **Release MBID + title** — pins the album version.
3. **Artist + album + title** — exact folded text triple.
4. **Artist + title** — accepted only when it identifies a single track.

Text comparison uses folded values (case, accents and typographic punctuation normalised).
Ambiguous results are never guessed: they are recorded as `unmatched` with reason `ambiguous`.
No candidate is recorded as `not_owned`. Unmatched listens are retried after the next crawl.

## Delivery and echo prevention

Matched listens are delivered in batches using Subsonic `scrobble` with explicit millisecond
timestamps, so ordering does not matter and backfill is safe. Every attempt updates the
per-server delivery row; retries are bounded by `adapter.max_attempts`. With
`adapter.log_only = true`, listens are matched and recorded as `logged` but `scrobble` is never
called, making test rows terminal so they are not replayed later.

To avoid writing back plays a server itself exported to ListenBrainz:

- `exclude_sources` skips listens whose source fields match a server's own marker. The default
  is derived from the detected server flavour (`LMS` for LMS, `navidrome` for Navidrome); an
  explicit value, including an empty list, overrides it.
- The ledger echo check skips a listen when a delivered row for the same server already has
  the same `(listened_at, recording_mbid)` with a different `identity`. This catches echoes
  whose identity changed through ListenBrainz metadata mapping.

For setups with multiple servers of the same kind, a separate `listenbrainz-proxy` can rewrite
the origin marker per instance. `slb doctor` probes an optional per-server `proxy_url` and
checks that its `/healthz` marker matches the effective `exclude_sources`.

Keep a server's Last.fm export disabled when it also exports to ListenBrainz: ListenBrainz
deduplicates identical re-submissions, Last.fm does not.

## Configuration and startup

Configuration precedence is **CLI flag > environment > TOML file > default**. A config file
supplies structure and multiple `[[server]]` entries; secrets can stay in the environment or
in mounted files. Credentials are redacted from logs and `slb config show`.

Server flavour is detected from the OpenSubsonic response root (`type`, `serverVersion`,
`openSubsonic`) and can be overridden with `kind`. `slb doctor` runs startup probes for the
configuration, state directory, database, ListenBrainz/ingress, and each server's ping,
capabilities, album list, album detail MBIDs and `search3` behaviour.

## Failure behaviour

| Situation | Result |
|---|---|
| Server unavailable | Ingestion continues; pending deliveries drain on recovery |
| ListenBrainz unavailable | Ingress and delivery continue; poll mode retries with backoff |
| Process killed mid-batch | Durable state; at-least-once redelivery guarded by the ledger |
| Interrupted crawl | Previous index remains valid; crawl state resumes |
| Index stale or missing | Matching falls back to live `search3` or waits for the next crawl |

SQLite is configured with WAL, `busy_timeout`, and one writer at a time. A small per-row yield
keeps large crawls from starving playback on low-power servers.

## Security

- Ingress authentication uses a single token/API key; request lines and query strings are
  never logged.
- Credentials are wrapped as secret values and redacted from logs and configuration output.
- TLS verification is enabled by default and can be disabled per server.
- Bind the ingress to localhost, a trusted LAN or a container network; the token is the only
  authentication.

## Testing

The test suite is offline: HTTP clients are exercised through `httpx.MockTransport` and
pipeline tests use fake clients. CI runs linting, formatting, strict mypy and pytest on
Python 3.11 and 3.12.
