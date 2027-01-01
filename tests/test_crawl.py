from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from slb.config import Secret, ServerConfig
from slb.crawl import (
    CrawlError,
    crawl_library,
    incremental_refresh,
    last_full_crawl_at,
    load_index,
    maybe_incremental_refresh,
)
from slb.db import connect, migrate


def album(album_id: str, song_count: int, *, release_mbid: str | None = None) -> dict:
    return {
        "id": album_id,
        "name": f"Album {album_id}",
        "musicBrainzId": release_mbid,
        "song": [
            {
                "id": f"{album_id}-{index}",
                "title": f"Song {index}",
                "artist": "Artist",
                "duration": 100 + index,
            }
            for index in range(song_count)
        ],
    }


class FakeAlbumWalk:
    """A server without empty-query search support: only getAlbumList2 + getAlbum."""

    def __init__(self: Any, albums: list[dict], *, page_size: int = 2) -> None:
        self._albums = albums
        self._page_size = page_size

    def get_album_list2(
        self: Any, *, list_type: str = "alphabeticalByName", size: int = 500, offset: int = 0
    ) -> Any:
        nodes = [{"id": item["id"]} for item in self._albums]
        return nodes[offset : offset + min(size, self._page_size)]

    def get_album(self: Any, album_id: str) -> Any:
        return next(item for item in self._albums if item["id"] == album_id)


class FakeSearchPaging:
    """LMS behaviour: an empty search3 query pages albums and songs, ordered by id."""

    def __init__(self: Any, albums: list[dict], *, page_size: int = 2) -> None:
        self._albums = albums
        self._page_size = page_size
        self.requests = 0

    def search3_page(
        self: Any,
        query: str,
        *,
        song_count: int = 0,
        song_offset: int = 0,
        album_count: int = 0,
        album_offset: int = 0,
        artist_count: int = 0,
        artist_offset: int = 0,
    ) -> dict:
        self.requests += 1
        size = self._page_size
        page: dict = {}

        if album_count:
            nodes = [
                {"id": item["id"], "name": item["name"], "musicBrainzId": item.get("musicBrainzId")}
                for item in self._albums
            ]
            page["album"] = nodes[album_offset : album_offset + min(album_count, size)]

        if song_count:
            songs = [
                {**song, "albumId": item["id"], "album": item["name"]}
                for item in self._albums
                for song in item["song"]
            ]
            page["song"] = songs[song_offset : song_offset + min(song_count, size)]

        return page


class FakeClampedPages:
    """Returns at most ``cap`` albums per request, whatever the requested page size."""

    def __init__(self: Any, ids: list[str], cap: int) -> None:
        self._ids = ids
        self._cap = cap

    def search3_page(
        self: Any,
        query: str,
        *,
        song_count: int = 0,
        song_offset: int = 0,
        album_count: int = 0,
        album_offset: int = 0,
        artist_count: int = 0,
        artist_offset: int = 0,
    ) -> dict:
        page: dict = {}
        if album_count:
            size = min(album_count, self._cap)
            page["album"] = [
                {"id": item_id, "name": f"Album {item_id}"}
                for item_id in self._ids[album_offset : album_offset + size]
            ]
        if song_count:
            page["song"] = []
        return page


class FakeStuckPaging:
    """Returns the same album for every offset."""

    def search3_page(
        self: Any, query: str, *, song_count: int = 0, album_count: int = 0, **kwargs: Any
    ) -> dict:
        page: dict = {}
        if album_count:
            page["album"] = [{"id": "stuck", "name": "Stuck"}]
        if song_count:
            page["song"] = []
        return page


def server() -> ServerConfig:
    return ServerConfig(name="lms", url="https://example.test/rest", api_key=Secret("key"))


def test_search3_strategy_pages_albums_then_songs(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    lines: list[str] = []
    try:
        migrate(connection)
        client = FakeSearchPaging(
            [album(str(index), 2, release_mbid=f"rel-{index}") for index in range(5)], page_size=2
        )
        result = crawl_library(
            connection,
            server(),
            client,
            page_size=2,
            delay=0,
            progress=lines.append,
            now=1_000,
        )
        rows = connection.execute(
            "SELECT release_mbid FROM track_index ORDER BY song_id"
        ).fetchall()
        index = load_index(connection, "lms")
    finally:
        connection.close()

    assert result.strategy == "search3"
    assert (result.albums, result.songs) == (5, 10)
    assert index.size == 10
    # Release MBIDs come from the album page and are joined locally through albumId.
    assert {row["release_mbid"] for row in rows} == {f"rel-{index}" for index in range(5)}
    assert result.requests > 0
    assert lines[-1].startswith("  done:")
    assert "(search3 strategy," in lines[-1]
    assert "requests" in lines[-1]
    assert any(line.startswith("  albums complete: 5") for line in lines)


def test_search3_strategy_needs_far_fewer_requests_than_album_walk(tmp_path: Path) -> None:
    albums = [album(str(index), 3, release_mbid=f"rel-{index}") for index in range(100)]
    page_size = 50

    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        client = FakeSearchPaging(albums, page_size=page_size)
        result = crawl_library(
            connection, server(), client, page_size=page_size, delay=0, now=1_000
        )
    finally:
        connection.close()

    assert result.songs == 300
    assert client.requests <= 20  # ~10, versus 100+ for the album walk


def test_album_walk_is_used_when_empty_query_returns_nothing(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    lines: list[str] = []
    try:
        migrate(connection)
        result = crawl_library(
            connection,
            server(),
            FakeAlbumWalk([album("1", 2), album("2", 3)], page_size=2),
            page_size=2,
            delay=0,
            progress=lines.append,
            progress_interval=0.0,
            now=1_000,
        )
        index = load_index(connection, "lms")
    finally:
        connection.close()

    assert result.strategy == "albums"
    assert (result.albums, result.songs) == (2, 5)
    assert index.size == 5
    assert any("2 albums, 5 songs" in line for line in lines)


def test_crawl_prunes_rows_not_seen_in_this_pass(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        connection.execute(
            "INSERT INTO track_index (server_id, song_id, title, folded_title, last_seen_at) "
            "VALUES ('lms', 'gone', 'Old', 'old', 1)"
        )
        result = crawl_library(
            connection,
            server(),
            FakeAlbumWalk([album("1", 1)], page_size=10),
            page_size=10,
            delay=0,
            now=1_000,
        )
        remaining = {
            row["song_id"]
            for row in connection.execute("SELECT song_id FROM track_index WHERE server_id = 'lms'")
        }
    finally:
        connection.close()

    assert result.songs == 1
    assert remaining == {"1-0"}


def test_short_pages_do_not_truncate_the_index(tmp_path: Path) -> None:
    """A page shorter than requested is not necessarily the end of the library."""
    connection = connect(tmp_path / "slb.sqlite3")
    lines: list[str] = []
    try:
        migrate(connection)
        result = crawl_library(
            connection,
            server(),
            FakeClampedPages(["1", "2", "3", "4", "5"], cap=3),
            page_size=500,
            delay=0,
            progress=lines.append,
            progress_interval=0.0,
            now=1_000,
        )
    finally:
        connection.close()

    assert result.strategy == "search3"
    assert result.albums == 5
    assert any("of 500 albums" in line for line in lines)


def test_repeated_page_aborts_instead_of_truncating(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        with pytest.raises(CrawlError):
            crawl_library(
                connection,
                server(),
                FakeStuckPaging(),
                page_size=500,
                delay=0,
                now=1_000,
            )
    finally:
        connection.close()


def test_index_age_falls_back_to_last_seen_at(tmp_path: Path) -> None:
    """An index built before crawl_state existed still reports its age."""
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        connection.execute(
            "INSERT INTO track_index (server_id, song_id, title, folded_title, last_seen_at) "
            "VALUES ('lms', '1', 'Title', 'title', 1234)"
        )
        assert last_full_crawl_at(connection, "lms") == 1234
        assert last_full_crawl_at(connection, "unknown") is None
    finally:
        connection.close()


def test_crawl_yields_configured_time_per_indexed_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr("slb.crawl.time.sleep", sleep_calls.append)
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        client = FakeSearchPaging([album("1", 2, release_mbid="rel-1")], page_size=10)
        crawl_library(
            connection,
            server(),
            client,
            page_size=10,
            delay=0,
            yield_time=0.01,
            now=1_000,
        )
    finally:
        connection.close()

    # One album row and two song rows, each paused after its committed page.
    assert sleep_calls == [pytest.approx(0.01), pytest.approx(0.02)]


def test_zero_yield_time_does_not_sleep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr("slb.crawl.time.sleep", sleep_calls.append)
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        client = FakeSearchPaging([album("1", 2)], page_size=10)
        crawl_library(
            connection,
            server(),
            client,
            page_size=10,
            delay=0,
            yield_time=0,
            now=1_000,
        )
    finally:
        connection.close()

    assert sleep_calls == []


def test_crawl_is_idempotent(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        client = FakeSearchPaging([album("1", 2, release_mbid="rel-1")], page_size=10)
        crawl_library(connection, server(), client, page_size=10, delay=0, now=1_000)
        crawl_library(connection, server(), client, page_size=10, delay=0, now=2_000)
        rows = connection.execute("SELECT COUNT(*) AS n FROM track_index").fetchone()["n"]
    finally:
        connection.close()

    assert rows == 2


class FakeIncrementalClient:
    """Newest-first album list plus a scripted getScanStatus."""

    def __init__(self: Any, newest: list[dict], *, scanning: bool = False) -> None:
        self._albums = {item["id"]: item for item in newest}
        self._newest = list(newest)
        self.scanning = scanning
        self.scan_calls = 0
        self.album_list_calls = 0
        self.album_detail_calls = 0

    def get_scan_status(self: Any) -> dict:
        self.scan_calls += 1
        return {"scanning": self.scanning}

    def get_album_list2(
        self: Any, *, list_type: str = "alphabeticalByName", size: int = 500, offset: int = 0
    ) -> Any:
        assert list_type == "newest"
        self.album_list_calls += 1
        nodes = [
            {"id": item["id"], "name": item["name"], "musicBrainzId": item.get("musicBrainzId")}
            for item in self._newest
        ]
        return nodes[offset : offset + size]

    def get_album(self: Any, album_id: str) -> Any:
        self.album_detail_calls += 1
        return self._albums[album_id]


def _incremental_server() -> ServerConfig:
    return ServerConfig(
        name="lms",
        url="https://example.test/rest",
        api_key=Secret("key"),
        scan_poll_interval=10,
        incremental_interval=3600,
    )


def _seed_old_album(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO track_index "
        "(server_id, song_id, recording_mbid, release_mbid, title, folded_title, "
        " artist, album, folded_album, duration_s, last_seen_at) "
        "VALUES ('lms', 'old-0', 'rec-old', 'rel-old', 'Old Song', 'old song', "
        "'Artist', 'Old Album', 'old album', 180, 1000)"
    )
    connection.execute(
        "INSERT INTO crawl_state "
        "(server_id, last_full_crawl_at, last_incremental_at, last_scan_seen) "
        "VALUES ('lms', 1000, 1000, 0)"
    )


def test_incremental_refresh_adds_newest_albums_and_stops_at_known(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    new_album = album("new", 2, release_mbid="rel-new")
    old_album = album("old", 1, release_mbid="rel-old")
    client = FakeIncrementalClient([new_album, old_album])
    try:
        migrate(connection)
        _seed_old_album(connection)
        result = incremental_refresh(
            connection,
            _incremental_server(),
            client,
            delay=0,
            now=2000,
        )
        rows = {
            row["song_id"]: row["album"]
            for row in connection.execute("SELECT song_id, album FROM track_index ORDER BY song_id")
        }
        cursor = connection.execute(
            "SELECT cursor FROM crawl_state WHERE server_id = 'lms'"
        ).fetchone()["cursor"]
    finally:
        connection.close()

    assert result.albums == 1
    assert result.songs == 2
    assert result.complete is True
    assert rows == {
        "new-0": "Album new",
        "new-1": "Album new",
        "old-0": "Old Album",
    }
    assert cursor is None
    # New album detail + old boundary album detail, plus one list request.
    assert client.album_detail_calls == 2
    assert client.album_list_calls == 1


def test_incremental_refresh_resumes_with_cursor_after_limit(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    albums = [
        album("a", 1, release_mbid="rel-a"),
        album("b", 1, release_mbid="rel-b"),
        album("old", 1, release_mbid="rel-old"),
    ]
    client = FakeIncrementalClient(albums)
    try:
        migrate(connection)
        _seed_old_album(connection)
        first = incremental_refresh(
            connection, _incremental_server(), client, limit=1, delay=0, now=2000
        )
        cursor = connection.execute(
            "SELECT cursor FROM crawl_state WHERE server_id = 'lms'"
        ).fetchone()["cursor"]
        second = incremental_refresh(
            connection, _incremental_server(), client, limit=1, delay=0, now=3000
        )
        third = incremental_refresh(
            connection, _incremental_server(), client, limit=1, delay=0, now=4000
        )
    finally:
        connection.close()

    assert first.albums == 1
    assert first.complete is False
    assert cursor == "1"
    assert second.albums == 1
    assert second.complete is False
    assert third.albums == 0
    assert third.complete is True


def test_scan_falling_edge_triggers_incremental_refresh(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    new_album = album("new", 1, release_mbid="rel-new")
    old_album = album("old", 1, release_mbid="rel-old")
    client = FakeIncrementalClient([new_album, old_album], scanning=True)
    try:
        migrate(connection)
        _seed_old_album(connection)
        # First poll sees scanning=true: no crawl/incremental.
        while_scanning = maybe_incremental_refresh(
            connection, _incremental_server(), client, now=1000
        )
        client.scanning = False
        # Next poll after scan_poll_interval sees the true -> false edge.
        after_scan = maybe_incremental_refresh(connection, _incremental_server(), client, now=1010)
        total = connection.execute("SELECT COUNT(*) AS n FROM track_index").fetchone()["n"]
    finally:
        connection.close()

    assert while_scanning is None
    assert after_scan is not None
    assert after_scan.albums == 1
    assert after_scan.songs == 1
    assert total == 2


def test_incremental_interval_is_the_safety_net_without_scan_support(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    new_album = album("new", 1, release_mbid="rel-new")
    old_album = album("old", 1, release_mbid="rel-old")

    class NoScanClient(FakeIncrementalClient):
        get_scan_status = None

    client = NoScanClient([new_album, old_album])
    try:
        migrate(connection)
        _seed_old_album(connection)
        not_due = maybe_incremental_refresh(connection, _incremental_server(), client, now=1000)
        due = maybe_incremental_refresh(connection, _incremental_server(), client, now=1000 + 3600)
    finally:
        connection.close()

    assert not_due is None
    assert due is not None
    assert due.albums == 1
    assert due.songs == 1


def test_incremental_refresh_does_not_run_while_scanning(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    new_album = album("new", 1, release_mbid="rel-new")
    old_album = album("old", 1, release_mbid="rel-old")
    client = FakeIncrementalClient([new_album, old_album], scanning=True)
    try:
        migrate(connection)
        _seed_old_album(connection)
        connection.execute("UPDATE crawl_state SET last_incremental_at = 0 WHERE server_id = 'lms'")
        result = maybe_incremental_refresh(connection, _incremental_server(), client, now=2000)
        total = connection.execute("SELECT COUNT(*) AS n FROM track_index").fetchone()["n"]
    finally:
        connection.close()

    assert result is None
    assert total == 1
