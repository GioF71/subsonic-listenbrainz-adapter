"""One synchronous pass: ingest listens, index the library, match, scrobble.

Deliberately narrow (step 2). No paging through history, no retry budget, no loops.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .config import BackfillPolicy, Config, ConfigError, ServerConfig, parse_backfill
from .crawl import (
    crawl_library,
    index_track_count,
    last_full_crawl_at,
    load_index,
    maybe_incremental_refresh,
    refresh_due,
)
from .db import transaction
from .match import IndexedTrack, Match, Outcome, ServerIndex, match_listen
from .models import ListenRecord, parse_listen
from .subsonic import SubsonicClient, SubsonicError

logger = logging.getLogger(__name__)

_INSERT_LISTEN = """
INSERT OR IGNORE INTO listens
    (identity, listened_at, recording_mbid, release_mbid, artist, title, release,
     duration_ms, raw, state, created_at, mbid_source, sources)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
"""

_HEAL_IDENTIFIERS = """
UPDATE listens SET
    recording_mbid = COALESCE(recording_mbid, ?),
    release_mbid   = COALESCE(release_mbid, ?),
    mbid_source    = COALESCE(mbid_source, ?),
    sources        = COALESCE(sources, ?)
WHERE identity = ?
"""

_UPSERT_DELIVERY = """
INSERT INTO deliveries
    (listen_id, server_id, state, song_id, confidence, attempts, last_error, updated_at)
VALUES (?, ?, ?, ?, ?, 1, ?, ?)
ON CONFLICT(listen_id, server_id) DO UPDATE SET
    state      = excluded.state,
    song_id    = excluded.song_id,
    confidence = excluded.confidence,
    attempts   = deliveries.attempts + 1,
    last_error = excluded.last_error,
    updated_at = excluded.updated_at
"""


@dataclass(slots=True)
class SyncReport:
    fetched: int = 0
    stored: int = 0
    indexed: int = 0
    albums: int = 0
    strategy: str = ""
    requests: int = 0
    elapsed: float = 0.0
    scrobbled: int = 0
    failed: int = 0
    crawled: bool = True
    age: str = ""
    skipped: int = 0
    echoes: int = 0
    logged: int = 0
    server_scrobbled: dict[str, int] = field(default_factory=dict)
    server_failed: dict[str, int] = field(default_factory=dict)
    server_logged: dict[str, int] = field(default_factory=dict)
    backfilled: int = 0
    backfill_policy: str = ""
    backfill_done: bool = False
    matched: dict[str, int] = field(default_factory=dict)
    unmatched: dict[str, int] = field(default_factory=dict)
    database: str = ""
    search_only: bool = False
    incremental_albums: int = 0
    incremental_songs: int = 0

    def lines(self) -> list[str]:
        def render(counts: dict[str, int]) -> str:
            return ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "none"

        if self.search_only:
            library = "library: search-only matching (existing index preserved untouched)"
        elif self.crawled:
            library = f"library: indexed {self.indexed} songs from {self.albums} albums" + (
                f" ({self.strategy}, {self.requests} requests, {self.elapsed:.1f}s)"
                if self.strategy
                else ""
            )
        else:
            library = (
                f"library: reused the existing index ({self.indexed} tracks, "
                f"crawled {self.age} ago)"
            )

        backfill = f"backfill: {self.backfill_policy}"
        if self.backfilled:
            backfill += f", {self.backfilled} imported"
        if self.backfill_done:
            backfill += " (complete)"

        delivery = f"scrobbled {self.scrobbled}, failed {self.failed}"
        if self.logged:
            delivery += f", logged {self.logged} (log-only)"
        if self.skipped:
            delivery += f", skipped {self.skipped} (excluded source)"
        if self.echoes:
            delivery += f", echoes {self.echoes} (ledger echo)"
        lines = [
            f"listens: fetched {self.fetched}, new {self.stored}",
            backfill,
            library,
        ]
        if self.incremental_albums or self.incremental_songs:
            lines.append(
                f"incremental: {self.incremental_albums} album(s), "
                f"{self.incremental_songs} new song(s)"
            )
        lines.extend(
            [
                f"matched: {render(self.matched)}",
                f"unmatched: {render(self.unmatched)}",
                delivery,
            ]
        )
        if self.database:
            lines.append(f"database: {self.database}")
        return lines


def store_listens(
    conn: sqlite3.Connection, records: Iterable[ListenRecord], *, now: int | None = None
) -> int:
    created = int(now if now is not None else time.time())
    stored = 0
    with transaction(conn):
        for record in records:
            sources = json.dumps(list(record.sources)) if record.sources else None
            cursor = conn.execute(
                _INSERT_LISTEN,
                (
                    record.identity,
                    record.listened_at,
                    record.recording_mbid,
                    record.release_mbid,
                    record.artist,
                    record.title,
                    record.album,
                    record.duration_ms,
                    record.raw,
                    created,
                    record.mbid_source,
                    sources,
                ),
            )
            stored += max(0, cursor.rowcount)
            if cursor.rowcount <= 0:
                # Already stored: identifiers or source strings may only now be known.
                conn.execute(
                    _HEAL_IDENTIFIERS,
                    (
                        record.recording_mbid,
                        record.release_mbid,
                        record.mbid_source,
                        sources,
                        record.identity,
                    ),
                )
    return stored


def _record_delivery(
    conn: sqlite3.Connection,
    listen_id: int,
    server_name: str,
    *,
    state: str,
    song_id: str | None = None,
    confidence: str | None = None,
    error: str | None = None,
) -> None:
    conn.execute(
        _UPSERT_DELIVERY,
        (listen_id, server_name, state, song_id, confidence, error, int(time.time())),
    )


def _pending(conn: sqlite3.Connection, server_name: str) -> list[tuple[int, ListenRecord]]:
    rows = conn.execute(
        """
        SELECT l.id, l.identity, l.listened_at, l.recording_mbid, l.release_mbid,
               l.artist, l.title, l.release, l.duration_ms, l.raw, l.mbid_source, l.sources
        FROM listens l
        LEFT JOIN deliveries d ON d.listen_id = l.id AND d.server_id = ?
        WHERE d.state IS NULL OR d.state IN ('pending', 'failed', 'unmatched')
        ORDER BY l.listened_at
        """,
        (server_name,),
    )
    return [
        (
            row["id"],
            ListenRecord(
                identity=row["identity"],
                listened_at=row["listened_at"],
                recording_mbid=row["recording_mbid"],
                release_mbid=row["release_mbid"],
                artist=row["artist"] or "",
                title=row["title"] or "",
                album=row["release"],
                duration_ms=row["duration_ms"],
                raw=row["raw"],
                mbid_source=row["mbid_source"],
                sources=tuple(json.loads(row["sources"])) if row["sources"] else (),
            ),
        )
        for row in rows
    ]


def _delivered_identities(
    conn: sqlite3.Connection, server_name: str
) -> dict[tuple[int, str], set[str]]:
    """Delivered listens per ``(listened_at, recording_mbid)`` for one server."""
    rows = conn.execute(
        """
        SELECT l.listened_at, l.recording_mbid, l.identity
        FROM deliveries d
        JOIN listens l ON l.id = d.listen_id
        WHERE d.server_id = ?
          AND d.state = 'delivered'
          AND l.recording_mbid IS NOT NULL
          AND l.recording_mbid <> ''
        """,
        (server_name,),
    )
    delivered: dict[tuple[int, str], set[str]] = {}
    for row in rows:
        key = (int(row["listened_at"]), str(row["recording_mbid"]))
        delivered.setdefault(key, set()).add(str(row["identity"]))
    return delivered


def _is_ledger_echo(record: ListenRecord, delivered: dict[tuple[int, str], set[str]]) -> bool:
    if not record.recording_mbid:
        return False
    identities = delivered.get((record.listened_at, record.recording_mbid))
    if not identities:
        return False
    return record.identity not in identities


def _human_age(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    minutes = seconds / 60
    if minutes < 90:
        return f"{minutes:.0f}m"
    hours = minutes / 60
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


def _needs_crawl(conn: sqlite3.Connection, server: ServerConfig, *, force: bool) -> bool:
    if force:
        return True
    # last_full_crawl_at falls back to MAX(last_seen_at), so None means no index exists.
    # Avoid counting the whole track_index on every idle poll.
    last = last_full_crawl_at(conn, server.name)
    if last is None:
        return True
    return int(time.time()) - last >= server.crawl_interval


def has_pending_deliveries(
    conn: sqlite3.Connection, server_name: str, *, include_unmatched: bool = True
) -> bool:
    states = "('pending', 'failed', 'unmatched')" if include_unmatched else "('pending', 'failed')"
    row = conn.execute(
        f"""
        SELECT 1
        FROM listens l
        LEFT JOIN deliveries d ON d.listen_id = l.id AND d.server_id = ?
        WHERE d.state IS NULL OR d.state IN {states}
        LIMIT 1
        """,
        (server_name,),
    ).fetchone()
    return row is not None


def has_delivery_work(
    conn: sqlite3.Connection, servers: Iterable[ServerConfig], *, search_only: bool = False
) -> bool:
    """Cheap check used by the serve loop before pinging servers or loading indexes."""
    for server in servers:
        if has_pending_deliveries(conn, server.name, include_unmatched=False):
            return True
        if not search_only and (
            _needs_crawl(conn, server, force=False) or refresh_due(conn, server)
        ):
            return True
    return False


def _mark_fully_delivered(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        UPDATE listens SET state = 'delivered'
        WHERE state <> 'delivered'
          AND EXISTS (SELECT 1 FROM deliveries d WHERE d.listen_id = listens.id)
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d WHERE d.listen_id = listens.id AND d.state <> 'delivered'
          )
        """
    )


@dataclass(slots=True)
class _PendingDelivery:
    listen_id: int
    song_id: str
    listened_at: int
    record: ListenRecord
    match: Match


def _increment(counts: dict[str, int], key: str, amount: int = 1) -> None:
    counts[key] = counts.get(key, 0) + amount


SEARCH_SONG_COUNT = 20


def _track_from_song(song: dict[str, Any]) -> IndexedTrack | None:
    song_id = song.get("id")
    title = song.get("title")
    if not song_id or not isinstance(title, str) or not title:
        return None
    artist = song.get("displayArtist") or song.get("artist")
    album = song.get("album")
    recording = song.get("musicBrainzId")
    duration = song.get("duration")
    duration_s = None
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        duration_s = int(duration)
    return IndexedTrack(
        song_id=str(song_id),
        recording_mbid=str(recording) if recording else None,
        release_mbid=None,
        title=title,
        artist=str(artist) if artist else None,
        album=str(album) if album else None,
        duration_s=duration_s,
    )


def _match_by_search(client: SubsonicClient, record: ListenRecord) -> Outcome:
    songs = client.search3(record.title)
    tracks = [track for track in (_track_from_song(song) for song in songs) if track is not None]
    return match_listen(record, ServerIndex(tracks))


def _deliver_server(
    config: Config,
    conn: sqlite3.Connection,
    server: ServerConfig,
    client: SubsonicClient,
    index: ServerIndex | None,
    report: SyncReport,
    *,
    exclude_sources: Iterable[str],
    dry_run: bool = False,
    log_only: bool = False,
    log_deliveries: bool = False,
    search_only: bool = False,
) -> None:
    entries: list[_PendingDelivery] = []
    excluded = {source.casefold() for source in exclude_sources}
    delivered = _delivered_identities(conn, server.name)

    for listen_id, record in _pending(conn, server.name):
        if excluded and excluded.intersection(record.sources):
            # The server produced this listen itself; writing it back would be an echo.
            report.skipped += 1
            if log_only and not dry_run:
                logger.info(
                    "log-only: skipped %r by %r on %r (excluded source)",
                    record.title,
                    record.artist,
                    server.name,
                )
            elif log_deliveries and not dry_run:
                logger.info(
                    "skipped excluded source on %r: %r by %r (sources: %s)",
                    server.name,
                    record.title,
                    record.artist,
                    ", ".join(record.sources) or "unknown",
                )
            if not dry_run:
                _record_delivery(
                    conn, listen_id, server.name, state="skipped", error="excluded source"
                )
            continue

        if _is_ledger_echo(record, delivered):
            # A delivered listen on this server has the same (listened_at, recording_mbid)
            # but a different identity: this is the server exporting our own scrobble.
            report.echoes += 1
            if log_only and not dry_run:
                logger.info(
                    "log-only: skipped %r by %r on %r (ledger echo)",
                    record.title,
                    record.artist,
                    server.name,
                )
            elif log_deliveries and not dry_run:
                logger.info(
                    "skipped ledger echo on %r: %r by %r "
                    "(same time/recording already delivered under another identity)",
                    server.name,
                    record.title,
                    record.artist,
                )
            if not dry_run:
                _record_delivery(conn, listen_id, server.name, state="skipped", error="ledger echo")
            continue

        if search_only:
            try:
                outcome = _match_by_search(client, record)
            except SubsonicError as exc:
                report.failed += 1
                _increment(report.server_failed, server.name)
                logger.warning("search failed for %r on %r: %s", record.title, server.name, exc)
                if not dry_run:
                    _record_delivery(conn, listen_id, server.name, state="failed", error=str(exc))
                continue
        else:
            if index is None:
                raise RuntimeError("library index is required when search_only is disabled")
            outcome = match_listen(record, index)
        if outcome.match is None:
            report.unmatched[outcome.reason] = report.unmatched.get(outcome.reason, 0) + 1
            if log_only:
                report.logged += 1
                _increment(report.server_logged, server.name)
                logger.info(
                    "log-only: unmatched [%s] on %r: %r by %r (album %r, at %s)",
                    outcome.reason,
                    server.name,
                    record.title,
                    record.artist,
                    record.album or "",
                    record.listened_at,
                )
            if dry_run:
                continue
            if log_only:
                _record_delivery(
                    conn,
                    listen_id,
                    server.name,
                    state="logged",
                    error=outcome.reason,
                )
                continue
            _record_delivery(conn, listen_id, server.name, state="unmatched", error=outcome.reason)
            continue

        match = outcome.match
        report.matched[match.tier] = report.matched.get(match.tier, 0) + 1
        if log_only:
            report.logged += 1
            _increment(report.server_logged, server.name)
            logger.info(
                "log-only: would scrobble %r by %r (album %r, at %s) to %r as song %s "
                "(tier %s, confidence %s)",
                record.title,
                record.artist,
                record.album or "",
                record.listened_at,
                server.name,
                match.song_id,
                match.tier,
                match.confidence,
            )
        if dry_run:
            continue
        if log_only:
            _record_delivery(
                conn,
                listen_id,
                server.name,
                state="logged",
                song_id=match.song_id,
                confidence=match.confidence,
            )
            continue

        entries.append(
            _PendingDelivery(
                listen_id=listen_id,
                song_id=match.song_id,
                listened_at=record.listened_at,
                record=record,
                match=match,
            )
        )
        _record_delivery(
            conn,
            listen_id,
            server.name,
            state="pending",
            song_id=match.song_id,
            confidence=match.confidence,
        )

    batch_size = max(1, config.adapter.batch_size)
    for start in range(0, len(entries), batch_size):
        chunk = entries[start : start + batch_size]
        try:
            client.scrobble([(entry.song_id, entry.listened_at) for entry in chunk])
        except SubsonicError as exc:
            report.failed += len(chunk)
            _increment(report.server_failed, server.name, len(chunk))
            logger.warning(
                "failed to scrobble %d listen(s) to %r: %s", len(chunk), server.name, exc
            )
            for entry in chunk:
                _record_delivery(
                    conn,
                    entry.listen_id,
                    server.name,
                    state="failed",
                    song_id=entry.song_id,
                    error=str(exc),
                )
            continue

        for entry in chunk:
            _record_delivery(
                conn, entry.listen_id, server.name, state="delivered", song_id=entry.song_id
            )
            report.scrobbled += 1
            _increment(report.server_scrobbled, server.name)
            if log_deliveries:
                logger.info(
                    "delivered scrobble to %r: %r by %r (album %r, at %s) -> song %s "
                    "(tier %s, confidence %s)",
                    server.name,
                    entry.record.title,
                    entry.record.artist,
                    entry.record.album or "",
                    entry.listened_at,
                    entry.song_id,
                    entry.match.tier,
                    entry.match.confidence,
                )


CATCH_UP_PAGES = 5
BACKFILL_PAGES = 1000


@dataclass(slots=True)
class IngestResult:
    fetched: int = 0
    stored: int = 0
    backfilled: int = 0
    backfill_done: bool = False


def _records(listens: list[dict[str, Any]]) -> list[ListenRecord]:
    return [record for record in (parse_listen(raw) for raw in listens) if record]


def _load_backfill_state(conn: sqlite3.Connection) -> tuple[int | None, bool, str]:
    row = conn.execute(
        "SELECT backfill_cursor, backfill_done, backfill_policy "
        "FROM ingest_state WHERE source = 'listenbrainz'"
    ).fetchone()
    if not row:
        return None, False, ""
    cursor = int(row["backfill_cursor"]) if row["backfill_cursor"] is not None else None
    return cursor, bool(row["backfill_done"]), str(row["backfill_policy"] or "")


def _save_backfill_state(
    conn: sqlite3.Connection, cursor: int | None, done: bool, policy: str
) -> None:
    conn.execute(
        "INSERT INTO ingest_state(source, backfill_cursor, backfill_done, backfill_policy, "
        "updated_at) VALUES ('listenbrainz', ?, ?, ?, ?) "
        "ON CONFLICT(source) DO UPDATE SET "
        "backfill_cursor = excluded.backfill_cursor, "
        "backfill_done = excluded.backfill_done, "
        "backfill_policy = excluded.backfill_policy, "
        "updated_at = excluded.updated_at",
        (cursor, 1 if done else 0, policy, int(time.time())),
    )


def _covers(completed: BackfillPolicy, requested: BackfillPolicy) -> bool:
    """True when a finished backfill already imported everything ``requested`` asks for."""
    if completed.mode == "all":
        return True
    if completed.mode != requested.mode:
        return False
    if requested.mode == "latest":
        return (completed.limit or 0) >= (requested.limit or 0)
    if requested.mode == "since":
        return (completed.since or 0) <= (requested.since or 0)
    return True


def _catch_up(
    conn: sqlite3.Connection,
    client: object,
    user: str | None,
    *,
    page_size: int,
    max_pages: int,
    result: IngestResult,
    overlap: int = 0,
    now: int | None = None,
) -> None:
    """Read the newest pages until a page brings nothing new.

    With ``overlap > 0``, keeps paging across already-known listens while they are still
    within the overlap window, catching listens that arrived slightly out of order.
    """
    cursor = None
    cutoff = None
    if overlap > 0:
        cutoff = int(now if now is not None else time.time()) - overlap
    for _ in range(max_pages):
        listens, _ = client.get_listens(user=user, count=page_size, max_ts=cursor)  # type: ignore[attr-defined]
        if not listens:
            return
        result.fetched += len(listens)
        records = _records(listens)
        new = store_listens(conn, records)
        result.stored += new
        if not records:
            return
        oldest = min(record.listened_at for record in records)
        if len(listens) < page_size:
            return
        if cutoff is not None:
            if oldest <= cutoff:
                return
        elif new == 0:
            return
        cursor = oldest


def _backfill(
    conn: sqlite3.Connection,
    client: object,
    user: str | None,
    policy: BackfillPolicy,
    *,
    cursor: int | None,
    page_size: int,
    max_pages: int,
    result: IngestResult,
) -> None:
    """One-shot history import, bounded by the policy; resumable through ``ingest_state``.

    ``cursor`` is where the previous pass stopped (``None`` on the first pass, which therefore
    starts at the newest listen).
    """
    done = False
    imported = 0
    taken = 0
    limit = policy.limit or 0

    for _ in range(max_pages):
        listens, _ = client.get_listens(user=user, count=page_size, max_ts=cursor)  # type: ignore[attr-defined]
        if not listens:
            done = True
            break

        result.fetched += len(listens)
        records = _records(listens)
        if policy.mode == "latest":
            records = records[: max(0, limit - taken)]
        if not records:
            done = True
            break

        new = store_listens(conn, records)
        imported += new
        taken += len(records)
        result.stored += new
        result.backfilled += new

        oldest = min(record.listened_at for record in records)
        cursor = oldest

        if policy.mode == "latest" and taken >= limit:
            done = True
            break
        if policy.mode == "since" and policy.since is not None and oldest <= policy.since:
            done = True
            break
        if len(listens) < page_size:
            done = True
            break

    _save_backfill_state(conn, cursor, done, str(policy))
    result.backfill_done = done


def run_delivery(
    config: Config,
    conn: sqlite3.Connection,
    server_clients: dict[str, SubsonicClient],
    report: SyncReport | None = None,
    *,
    delay: float = 0.0,
    dry_run: bool = False,
    force_refresh: bool = False,
    log_deliveries: bool = False,
    announce_fresh: bool = True,
    index_cache: dict[str, ServerIndex] | None = None,
    out: Callable[[str], None] = print,
) -> SyncReport:
    """Crawl libraries if needed, match and scrobble every pending listen.

    This is the delivery half of :func:`run_sync`, reused by ``slb serve`` after ingress has
    stored listens in the same ledger.
    """
    if report is None:
        report = SyncReport()
    search_only = config.adapter.search_only
    report.search_only = search_only
    if search_only:
        report.crawled = False

    for server in config.enabled_servers:
        client = server_clients.get(server.name)
        if client is None:
            continue

        # Ping once so the response root advertises the flavour before defaults are resolved.
        ping = getattr(client, "ping", None)
        if callable(ping):
            ping()
        flavour_fn = getattr(client, "flavour", None)
        flavour = flavour_fn() if callable(flavour_fn) else server.resolve_flavour()
        for warning in flavour.warnings:
            logger.warning("%s", warning)

        if search_only:
            if not has_pending_deliveries(conn, server.name):
                continue
            index: ServerIndex | None = None
        else:
            full_crawled = False
            if _needs_crawl(conn, server, force=force_refresh):
                out(f"indexing server {server.name!r}…")
                progress_prefix = (
                    f"server {server.name!r}: " if len(config.enabled_servers) > 1 else ""
                )
                crawl = crawl_library(
                    conn,
                    server,
                    client,
                    delay=delay,
                    yield_time=config.adapter.yield_time,
                    progress=out,
                    progress_prefix=progress_prefix,
                )
                full_crawled = True
                report.crawled = True
                report.albums += crawl.albums
                report.indexed += crawl.songs
                report.strategy = crawl.strategy
                report.requests += crawl.requests
                report.elapsed += crawl.elapsed
                if index_cache is not None:
                    index_cache.pop(server.name, None)
            else:
                tracks = index_track_count(conn, server.name)
                last = last_full_crawl_at(conn, server.name) or int(time.time())
                report.crawled = False
                report.indexed = tracks
                report.age = _human_age(max(0, int(time.time()) - last))
                if announce_fresh:
                    out(
                        f"index for {server.name!r} is fresh ({tracks} tracks, "
                        f"crawled {report.age} ago); skipping crawl"
                    )

            incremental = maybe_incremental_refresh(
                conn,
                server,
                client,
                delay=delay,
                yield_time=config.adapter.yield_time,
                progress=out,
                allow_incremental=not full_crawled,
            )
            if incremental is not None:
                report.incremental_albums += incremental.albums
                report.incremental_songs += incremental.songs
                if (incremental.albums or incremental.songs) and index_cache is not None:
                    index_cache.pop(server.name, None)

            if index_cache is not None:
                if not has_pending_deliveries(conn, server.name):
                    continue
                cached = index_cache.get(server.name)
                if cached is None:
                    cached = load_index(conn, server.name)
                    index_cache[server.name] = cached
                index = cached
            else:
                index = load_index(conn, server.name)

        _deliver_server(
            config,
            conn,
            server,
            client,
            index,
            report,
            exclude_sources=flavour.exclude_sources,
            dry_run=dry_run,
            log_only=config.adapter.log_only,
            log_deliveries=log_deliveries,
            search_only=search_only,
        )

    _mark_fully_delivered(conn)
    report.database = _database_summary(conn, search_only=search_only)
    return report


def run_sync(
    config: Config,
    conn: sqlite3.Connection,
    lb_client: object,
    server_clients: dict[str, SubsonicClient],
    *,
    page_size: int = 100,
    delay: float = 0.0,
    dry_run: bool = False,
    force_refresh: bool = False,
    backfill: BackfillPolicy | None = None,
    announce_fresh: bool = True,
    out: Callable[[str], None] = print,
) -> SyncReport:
    report = SyncReport()

    user = config.listenbrainz.user or lb_client.validate_token()  # type: ignore[attr-defined]
    policy = backfill or config.listenbrainz.backfill_policy
    report.backfill_policy = str(policy)

    ingest = IngestResult()
    cursor, done, completed_raw = _load_backfill_state(conn)
    try:
        completed = parse_backfill(completed_raw) if completed_raw else BackfillPolicy("none")
    except ConfigError:
        completed = BackfillPolicy("none")

    if policy.mode == "none" or (done and _covers(completed, policy)):
        _catch_up(
            conn,
            lb_client,
            user,
            page_size=page_size,
            max_pages=CATCH_UP_PAGES,
            result=ingest,
            overlap=config.listenbrainz.overlap,
        )
        ingest.backfill_done = True
    else:
        # `latest` always starts from the newest listen; deeper policies resume where they stopped.
        start = None if policy.mode == "latest" else cursor
        if start is not None:
            _catch_up(
                conn,
                lb_client,
                user,
                page_size=page_size,
                max_pages=CATCH_UP_PAGES,
                result=ingest,
                overlap=config.listenbrainz.overlap,
            )
        _backfill(
            conn,
            lb_client,
            user,
            policy,
            cursor=start,
            page_size=page_size,
            max_pages=BACKFILL_PAGES,
            result=ingest,
        )

    report.fetched = ingest.fetched
    report.stored = ingest.stored
    report.backfilled = ingest.backfilled
    report.backfill_done = ingest.backfill_done

    return run_delivery(
        config,
        conn,
        server_clients,
        report,
        delay=delay,
        dry_run=dry_run,
        force_refresh=force_refresh,
        announce_fresh=announce_fresh,
        out=out,
    )


def _database_summary(conn: sqlite3.Connection, *, search_only: bool = False) -> str:
    listens = conn.execute("SELECT COUNT(*) AS n FROM listens").fetchone()["n"]
    states = {
        row["state"]: row["n"]
        for row in conn.execute("SELECT state, COUNT(*) AS n FROM deliveries GROUP BY state")
    }
    rendered = ", ".join(f"{state} {count}" for state, count in sorted(states.items())) or "none"
    if search_only:
        return (
            f"search-only (existing index preserved untouched), {listens} stored listens "
            f"(deliveries: {rendered})"
        )
    tracks = conn.execute("SELECT COUNT(*) AS n FROM track_index").fetchone()["n"]
    return f"index holds {tracks} tracks, {listens} stored listens (deliveries: {rendered})"
