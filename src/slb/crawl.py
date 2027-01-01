"""Library crawl.

Preferred strategy: page ``search3`` with an empty query — albums first (to resolve release
MBIDs), then songs. One request per page of 500 items, instead of one request per album.

Fallback: ``getAlbumList2`` + ``getAlbum``, for servers that do not return data for an empty
query. Same index, just slower.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from .config import ServerConfig
from .db import transaction
from .match import IndexedTrack, ServerIndex
from .models import fold
from .subsonic import SubsonicClient, SubsonicError

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
INCREMENTAL_ALBUM_LIMIT = 500

_UPSERT = """
INSERT INTO track_index
    (server_id, song_id, recording_mbid, release_mbid, title, folded_title,
     artist, album, folded_album, duration_s, last_seen_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(server_id, song_id) DO UPDATE SET
    recording_mbid = excluded.recording_mbid,
    release_mbid   = excluded.release_mbid,
    title          = excluded.title,
    folded_title   = excluded.folded_title,
    artist         = excluded.artist,
    album          = excluded.album,
    folded_album   = excluded.folded_album,
    duration_s     = excluded.duration_s,
    last_seen_at   = excluded.last_seen_at
"""


class CrawlError(Exception):
    """The server's paging cannot be trusted; stop rather than silently truncate the index."""


@dataclass(slots=True)
class CrawlResult:
    albums: int = 0
    songs: int = 0
    strategy: str = ""
    requests: int = 0
    elapsed: float = 0.0


@dataclass(slots=True)
class IncrementalResult:
    albums: int = 0
    songs: int = 0
    requests: int = 0
    complete: bool = True


def supports_search_paging(client: SubsonicClient) -> bool:
    """True when an empty ``search3`` query returns data (the fast crawl path)."""
    probe = getattr(client, "search3_page", None)
    if probe is None:
        return False
    try:
        page = probe("", song_count=1, album_count=1)
    except SubsonicError:
        return False
    return bool(page.get("song") or page.get("album"))


def crawl_library(
    conn: sqlite3.Connection,
    server: ServerConfig,
    client: SubsonicClient,
    *,
    page_size: int = PAGE_SIZE,
    delay: float = 0.0,
    yield_time: float = 0.0,
    progress: Callable[[str], None] | None = None,
    progress_interval: float = 2.0,
    progress_prefix: str = "",
    now: int | None = None,
    strategy: str = "auto",
) -> CrawlResult:
    """Index every track, then prune rows not seen in this pass.

    Progress is time-based: at most one line per ``progress_interval`` seconds, however many
    items are flowing. A fast crawl therefore reports only its final line, which is the point.
    """
    started = int(now if now is not None else time.time())
    began = time.monotonic()
    chosen = strategy
    probed = False
    if chosen == "auto":
        probed = True
        chosen = "search3" if supports_search_paging(client) else "albums"

    result = CrawlResult(strategy=chosen, requests=1 if probed else 0)
    last_report = [time.monotonic()]

    def emit(message: str) -> None:
        if progress is None:
            return
        if not progress_prefix:
            progress(message)
            return
        stripped = message.lstrip()
        indent = message[: len(message) - len(stripped)]
        progress(f"{indent}{progress_prefix}{stripped}")

    def maybe_report() -> None:
        now = time.monotonic()
        if now - last_report[0] >= progress_interval:
            elapsed = now - began
            emit(f"  [{elapsed:5.1f}s] {result.albums} albums, {result.songs} songs indexed")
            last_report[0] = now

    def report_note(message: str) -> None:
        emit(message)

    if chosen == "search3":
        _crawl_with_search3(
            conn,
            server.name,
            client,
            started,
            page_size,
            delay,
            yield_time,
            result,
            maybe_report,
            report_note,
        )
    else:
        _crawl_with_albums(
            conn,
            server.name,
            client,
            started,
            page_size,
            delay,
            yield_time,
            result,
            maybe_report,
            report_note,
        )

    pruned = conn.execute(
        "DELETE FROM track_index WHERE server_id = ? AND last_seen_at < ?",
        (server.name, started),
    ).rowcount

    with transaction(conn):
        _record_full_crawl(conn, server.name, int(time.time()))

    result.elapsed = time.monotonic() - began
    suffix = f", pruned {pruned} stale" if pruned else ""
    emit(
        f"  done: {result.albums} albums, {result.songs} songs "
        f"({chosen} strategy, {result.requests} requests, {result.elapsed:.1f}s){suffix}"
    )

    return result


def _crawl_state_row(conn: sqlite3.Connection, server_name: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT cursor, last_incremental_at, last_scan_seen, last_scan_scanning "
        "FROM crawl_state WHERE server_id = ?",
        (server_name,),
    ).fetchone()
    return cast(sqlite3.Row | None, row)


def _save_scan_state(
    conn: sqlite3.Connection, server_name: str, at: int, scanning: bool | None
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO crawl_state(server_id, last_scan_seen, last_scan_scanning) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(server_id) DO UPDATE SET "
            "last_scan_seen = excluded.last_scan_seen, "
            "last_scan_scanning = excluded.last_scan_scanning",
            (server_name, at, None if scanning is None else int(scanning)),
        )


def _save_incremental_state(
    conn: sqlite3.Connection, server_name: str, at: int, cursor: str | None
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO crawl_state(server_id, last_incremental_at, cursor) VALUES (?, ?, ?) "
            "ON CONFLICT(server_id) DO UPDATE SET "
            "last_incremental_at = excluded.last_incremental_at, "
            "cursor = excluded.cursor",
            (server_name, at, cursor),
        )


def poll_scan_status(
    conn: sqlite3.Connection,
    server: ServerConfig,
    client: SubsonicClient,
    *,
    now: int | None = None,
) -> tuple[bool | None, bool]:
    """Poll ``getScanStatus`` when due; return ``(scanning, just_finished_edge)``.

    ``last_scan_seen = -1`` marks the endpoint unsupported so it is not retried every pass.
    """
    current = int(now if now is not None else time.time())
    row = _crawl_state_row(conn, server.name)
    last_seen = int(row["last_scan_seen"]) if row and row["last_scan_seen"] is not None else 0
    previous = row["last_scan_scanning"] if row else None
    if last_seen < 0:
        return None, False
    if last_seen != 0 and current - last_seen < server.scan_poll_interval:
        return (bool(previous) if previous is not None else None), False
    scan_method = getattr(client, "get_scan_status", None)
    if not callable(scan_method):
        _save_scan_state(conn, server.name, -1, None)
        return None, False
    try:
        status = scan_method() or {}
    except SubsonicError:
        logger.warning("getScanStatus failed for %r; disabling scan polling", server.name)
        _save_scan_state(conn, server.name, -1, None)
        return None, False
    scanning = bool(status.get("scanning"))
    edge = previous == 1 and not scanning
    _save_scan_state(conn, server.name, current, scanning)
    return scanning, edge


def refresh_due(conn: sqlite3.Connection, server: ServerConfig, *, now: int | None = None) -> bool:
    """Cheap time-based check for scan polling or the incremental safety-net timer."""
    current = int(now if now is not None else time.time())
    row = _crawl_state_row(conn, server.name)
    last_seen = int(row["last_scan_seen"]) if row and row["last_scan_seen"] is not None else 0
    previous = row["last_scan_scanning"] if row else None
    if last_seen >= 0 and (last_seen == 0 or current - last_seen >= server.scan_poll_interval):
        return True
    if previous == 1:
        return False
    last_inc = row["last_incremental_at"] if row else None
    if last_inc is None:
        last_inc = last_full_crawl_at(conn, server.name)
    if last_inc is None:
        return False
    return current - int(last_inc) >= server.incremental_interval


def incremental_refresh(
    conn: sqlite3.Connection,
    server: ServerConfig,
    client: SubsonicClient,
    *,
    limit: int = INCREMENTAL_ALBUM_LIMIT,
    page_size: int = PAGE_SIZE,
    delay: float = 0.0,
    yield_time: float = 0.0,
    progress: Callable[[str], None] | None = None,
    now: int | None = None,
) -> IncrementalResult:
    """Index newly added albums from ``getAlbumList2?type=newest`` only.

    Stops at the first album whose songs are all already indexed (or an empty album). Does not
    prune or refresh existing/modified albums; a full crawl remains the repair mechanism.
    """
    started = int(now if now is not None else time.time())
    result = IncrementalResult()

    def report_progress(suffix: str = "") -> None:
        if progress is not None and (result.albums or result.songs):
            progress(
                f"incremental refresh for {server.name!r}: {result.albums} new album(s), "
                f"{result.songs} new song(s){suffix}"
            )

    row = _crawl_state_row(conn, server.name)
    offset = 0
    if row and row["cursor"]:
        try:
            offset = max(0, int(str(row["cursor"])))
        except ValueError:
            offset = 0
    remaining = max(0, limit)

    while remaining > 0:
        albums = client.get_album_list2(list_type="newest", size=page_size, offset=offset)
        result.requests += 1
        if not albums:
            _save_incremental_state(conn, server.name, started, None)
            result.complete = True
            report_progress()
            return result

        for node in albums:
            album_id = str(node.get("id") or "")
            if not album_id:
                offset += 1
                continue
            detail = client.get_album(album_id)
            result.requests += 1
            songs = list(detail.get("song") or [])
            new_songs: list[dict[str, Any]] = []
            for song in songs:
                song_id = str(song.get("id") or "")
                if not song_id:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM track_index WHERE server_id = ? AND song_id = ?",
                    (server.name, song_id),
                ).fetchone()
                if exists is None:
                    new_songs.append(song)

            if not songs or not new_songs:
                _save_incremental_state(conn, server.name, started, None)
                result.complete = True
                report_progress()
                return result

            release_mbid = detail.get("musicBrainzId") or node.get("musicBrainzId") or None
            album_name = detail.get("name") or node.get("name") or None
            stored = 0
            with transaction(conn):
                for song in new_songs:
                    stored += _store_song(
                        conn,
                        server.name,
                        song,
                        str(release_mbid) if release_mbid else None,
                        str(album_name) if album_name else None,
                        started,
                    )
            result.albums += 1
            result.songs += stored
            offset += 1
            remaining -= 1
            if yield_time > 0 and stored > 0:
                time.sleep(yield_time * stored)
            if delay:
                time.sleep(delay)
            if remaining <= 0:
                break

        if remaining <= 0:
            _save_incremental_state(conn, server.name, started, str(offset))
            result.complete = False
            report_progress(" (continues next pass)")
            return result
        if len(albums) < page_size:
            _save_incremental_state(conn, server.name, started, None)
            result.complete = True
            report_progress()
            return result

    _save_incremental_state(conn, server.name, started, None)
    report_progress()
    return result


def maybe_incremental_refresh(
    conn: sqlite3.Connection,
    server: ServerConfig,
    client: SubsonicClient,
    *,
    delay: float = 0.0,
    yield_time: float = 0.0,
    progress: Callable[[str], None] | None = None,
    now: int | None = None,
    allow_incremental: bool = True,
) -> IncrementalResult | None:
    """Poll scan status if due and run incremental refresh on edge or timer."""
    current = int(now if now is not None else time.time())
    row = _crawl_state_row(conn, server.name)
    last_inc = row["last_incremental_at"] if row else None
    if last_inc is None:
        last_inc = last_full_crawl_at(conn, server.name)
    scanning, edge = poll_scan_status(conn, server, client, now=current)
    if not allow_incremental or scanning is True:
        return None
    inc_due = edge or last_inc is None or current - int(last_inc) >= server.incremental_interval
    if not inc_due:
        return None
    return incremental_refresh(
        conn,
        server,
        client,
        delay=delay,
        yield_time=yield_time,
        progress=progress,
        now=current,
    )


def _yield_rows(yield_time: float, rows: int) -> None:
    """Pause after a committed page, without holding the SQLite write transaction open."""
    if yield_time > 0 and rows > 0:
        time.sleep(yield_time * rows)


def _crawl_with_search3(
    conn: sqlite3.Connection,
    server_name: str,
    client: SubsonicClient,
    started: int,
    page_size: int,
    delay: float,
    yield_time: float,
    result: CrawlResult,
    report_progress: Callable[[], None],
    report_note: Callable[[str], None],
) -> None:
    # Albums carry the release MBID, which song nodes do not expose; collect them first.
    album_meta: dict[str, tuple[str | None, str | None]] = {}
    offset = 0
    seen: set[str] = set()
    while True:
        page = client.search3_page(
            "", album_count=page_size, album_offset=offset, song_count=0, artist_count=0
        )
        result.requests += 1
        albums = page.get("album") or []
        if not albums:
            break

        first_id = str(albums[0].get("id") or "")
        if first_id in seen:
            raise CrawlError(
                f"server returned album {first_id} again for offset {offset}; "
                "paging is not honoured, refusing to build a truncated index"
            )
        seen.add(first_id)

        if len(albums) < page_size:
            # Not necessarily the end: keep paging from where the data actually stopped.
            report_note(
                f"  note: page at offset {offset} returned {len(albums)} of {page_size} albums"
            )

        with transaction(conn):
            for album in albums:
                album_id = str(album.get("id") or "")
                if not album_id:
                    continue
                album_meta[album_id] = (
                    album.get("musicBrainzId") or None,
                    album.get("name") or None,
                )
                result.albums += 1
                report_progress()
        offset += len(albums)
        _yield_rows(yield_time, len(albums))
        if delay:
            time.sleep(delay)

    # The album phase is over: state the exact total so it cannot be confused with a sample.
    report_note(f"  albums complete: {result.albums}")

    offset = 0
    seen.clear()
    while True:
        page = client.search3_page(
            "", song_count=page_size, song_offset=offset, album_count=0, artist_count=0
        )
        result.requests += 1
        songs = page.get("song") or []
        if not songs:
            break

        first_id = str(songs[0].get("id") or "")
        if first_id in seen:
            raise CrawlError(
                f"server returned song {first_id} again for offset {offset}; "
                "paging is not honoured, refusing to build a truncated index"
            )
        seen.add(first_id)

        if len(songs) < page_size:
            report_note(
                f"  note: page at offset {offset} returned {len(songs)} of {page_size} songs"
            )

        stored = 0
        with transaction(conn):
            for song in songs:
                album_id = str(song.get("albumId") or "")
                release_mbid, album_name = album_meta.get(
                    album_id, (None, song.get("album") or None)
                )
                count = _store_song(conn, server_name, song, release_mbid, album_name, started)
                stored += count
                result.songs += count
                report_progress()
        offset += len(songs)
        _yield_rows(yield_time, stored)
        if delay:
            time.sleep(delay)


def _crawl_with_albums(
    conn: sqlite3.Connection,
    server_name: str,
    client: SubsonicClient,
    started: int,
    page_size: int,
    delay: float,
    yield_time: float,
    result: CrawlResult,
    report_progress: Callable[[], None],
    report_note: Callable[[str], None],
) -> None:
    offset = 0
    seen: set[str] = set()
    while True:
        albums = client.get_album_list2(size=page_size, offset=offset)
        result.requests += 1
        if not albums:
            break

        first_id = str(albums[0].get("id") or "")
        if first_id in seen:
            raise CrawlError(
                f"server returned album {first_id} again for offset {offset}; "
                "paging is not honoured, refusing to build a truncated index"
            )
        seen.add(first_id)

        if len(albums) < page_size:
            report_note(
                f"  note: page at offset {offset} returned {len(albums)} of {page_size} albums"
            )

        for album in albums:
            album_id = str(album.get("id") or "")
            if not album_id:
                continue
            detail = client.get_album(album_id)
            result.requests += 1
            if delay:
                time.sleep(delay)

            release_mbid = detail.get("musicBrainzId") or None
            album_name = detail.get("name") or None
            stored = 0
            with transaction(conn):
                for song in detail.get("song") or []:
                    count = _store_song(conn, server_name, song, release_mbid, album_name, started)
                    stored += count
                    result.songs += count
            result.albums += 1
            report_progress()
            _yield_rows(yield_time, stored + 1)

        offset += len(albums)


def _store_song(
    conn: sqlite3.Connection,
    server_name: str,
    song: dict[str, Any],
    release_mbid: str | None,
    album_name: str | None,
    started: int,
) -> int:
    song_id = str(song.get("id") or "")
    title = str(song.get("title") or "")
    if not song_id or not title:
        return 0

    artist = song.get("displayArtist") or song.get("artist") or None
    duration = song.get("duration")
    conn.execute(
        _UPSERT,
        (
            server_name,
            song_id,
            song.get("musicBrainzId") or None,
            release_mbid,
            title,
            fold(title),
            artist,
            album_name,
            fold(album_name),
            int(duration) if isinstance(duration, int) else None,
            started,
        ),
    )
    return 1


def _record_full_crawl(conn: sqlite3.Connection, server_name: str, at: int) -> None:
    conn.execute(
        "INSERT INTO crawl_state(server_id, last_full_crawl_at, last_incremental_at, cursor) "
        "VALUES (?, ?, ?, NULL) "
        "ON CONFLICT(server_id) DO UPDATE SET "
        "last_full_crawl_at = excluded.last_full_crawl_at, "
        "last_incremental_at = excluded.last_incremental_at, "
        "cursor = NULL",
        (server_name, at, at),
    )


def index_track_count(conn: sqlite3.Connection, server_name: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM track_index WHERE server_id = ?", (server_name,)
    ).fetchone()
    return int(row["n"]) if row else 0


def last_full_crawl_at(conn: sqlite3.Connection, server_name: str) -> int | None:
    """When the index was last built, from crawler state or, failing that, from the rows.

    ``last_seen_at`` is stamped on every row by the crawl that wrote it, so an index built
    before ``crawl_state`` existed still reports its age instead of triggering a full recrawl.
    """
    row = conn.execute(
        "SELECT last_full_crawl_at FROM crawl_state WHERE server_id = ?", (server_name,)
    ).fetchone()
    if row and row["last_full_crawl_at"] is not None:
        return int(row["last_full_crawl_at"])

    row = conn.execute(
        "SELECT MAX(last_seen_at) AS at FROM track_index WHERE server_id = ?", (server_name,)
    ).fetchone()
    if row and row["at"] is not None:
        return int(row["at"])
    return None


def load_index(conn: sqlite3.Connection, server_name: str) -> ServerIndex:
    rows = conn.execute(
        "SELECT song_id, recording_mbid, release_mbid, title, artist, album, duration_s "
        "FROM track_index WHERE server_id = ?",
        (server_name,),
    )
    return ServerIndex(
        IndexedTrack(
            song_id=row["song_id"],
            recording_mbid=row["recording_mbid"],
            release_mbid=row["release_mbid"],
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            duration_s=row["duration_s"],
        )
        for row in rows
    )
