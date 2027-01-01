from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from slb.config import (
    AdapterConfig,
    BackfillPolicy,
    Config,
    ListenBrainzConfig,
    Secret,
    ServerConfig,
)
from slb.db import connect, migrate
from slb.listenbrainz import ListenBrainzError
from slb.models import parse_listen
from slb.run import run_poll
from slb.sync import run_delivery, run_sync, store_listens


def make_config(tmp_path: Path) -> Config:
    return Config(
        state_dir=tmp_path,
        listenbrainz=ListenBrainzConfig(token=Secret("token")),
        adapter=AdapterConfig(batch_size=50, yield_time=0),
        servers=[ServerConfig(name="lms", url="https://example.test/rest", api_key=Secret("key"))],
    )


class FakeListenBrainz:
    def __init__(self: Any, listens: list[dict]) -> None:
        self._listens = listens

    def validate_token(self: Any) -> str:
        return "gio"

    def get_listens(
        self: Any, *, user: str | None = None, count: int = 100, max_ts: int | None = None
    ) -> Any:
        return self._listens, len(self._listens)


class FlavourFakeSubsonic:
    """Fake exposing the ping/flavour interface used by the real client."""

    def __init__(self: Any, server: Any, detected_type: str | None = None) -> None:
        self._delegate = FakeSubsonic()
        self.server = server
        self.detected_type = detected_type
        self.pings = 0

    def ping(self: Any) -> dict:
        self.pings += 1
        return {"status": "ok"}

    def flavour(self: Any) -> Any:
        return self.server.resolve_flavour(detected_type=self.detected_type)

    def __getattr__(self: Any, name: str) -> Any:
        return getattr(self._delegate, name)


class FakeSubsonic:
    def __init__(self: Any) -> None:
        self.scrobbles: list[list[tuple[str, int]]] = []
        self.search_calls: list[str] = []
        self.crawls = 0
        self._albums = [{"id": "1", "name": "Album"}]
        self._details = {
            "1": {
                "id": "1",
                "name": "Album",
                "musicBrainzId": "rel-1",
                "song": [
                    {
                        "id": "10",
                        "title": "Song One",
                        "musicBrainzId": "rec-1",
                        "artist": "Artist",
                        "duration": 200,
                    },
                    {
                        "id": "11",
                        "title": "Song Two",
                        "musicBrainzId": "rec-2",
                        "artist": "Artist",
                        "duration": 210,
                    },
                ],
            }
        }

    def get_album_list2(
        self: Any, *, list_type: str = "alphabeticalByName", size: int = 500, offset: int = 0
    ) -> Any:
        if offset == 0:  # a new crawl pass starts at offset 0
            self.crawls += 1
        return self._albums if offset == 0 else []

    def get_album(self: Any, album_id: str) -> Any:
        return self._details[album_id]

    def search3(self: Any, query: str, *, song_count: int = 20, song_offset: int = 0) -> Any:
        self.search_calls.append(query)
        songs = [song for detail in self._details.values() for song in detail.get("song") or []]
        matched = [
            song for song in songs if query.casefold() in str(song.get("title", "")).casefold()
        ]
        return matched[song_offset : song_offset + song_count]

    def scrobble(self: Any, entries: list[tuple[str, int]], *, submission: bool = True) -> None:
        self.scrobbles.append(list(entries))


def listens() -> list[dict]:
    return [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"recording_mbid": "rec-1"},
            },
        },
        {
            "listened_at": 1_700_000_100,
            "track_metadata": {
                "track_name": "Song Two",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {},
            },
        },
    ]


def test_one_pass_matches_by_mbid_and_by_text(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(listens()),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert (report.fetched, report.stored, report.indexed, report.albums) == (2, 2, 2, 1)
    assert report.scrobbled == 2
    assert report.failed == 0
    assert report.matched == {"recording_mbid": 1, "artist+album+title": 1}
    assert server.scrobbles == [[("10", 1_700_000_000), ("11", 1_700_000_100)]]


def test_second_pass_scrobbles_nothing(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        lb_client = FakeListenBrainz(listens())
        run_sync(config, connection, lb_client, {"lms": server}, delay=0, out=lambda line: None)
        second = run_sync(
            config, connection, lb_client, {"lms": server}, delay=0, out=lambda line: None
        )
        delivered = connection.execute(
            "SELECT COUNT(*) AS n FROM deliveries WHERE state = 'delivered'"
        ).fetchone()["n"]
    finally:
        connection.close()

    assert second.stored == 0
    assert second.scrobbled == 0
    assert len(server.scrobbles) == 1
    assert delivered == 2
    # The index is fresh, so the second pass must not crawl the library again.
    assert server.crawls == 1
    assert second.crawled is False
    assert second.indexed == 2


def test_refresh_forces_another_crawl(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        lb_client = FakeListenBrainz(listens())
        run_sync(config, connection, lb_client, {"lms": server}, delay=0, out=lambda line: None)
        forced = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            delay=0,
            force_refresh=True,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert server.crawls == 2
    assert forced.crawled is True


def test_run_sync_uses_the_configured_crawl_yield_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr("slb.crawl.time.sleep", sleep_calls.append)
    config = make_config(tmp_path)
    config.adapter.yield_time = 0.05
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            FakeListenBrainz([]),
            {"lms": FakeSubsonic()},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    # FakeSubsonic walks one album with two songs: 3 yielded rows at 50ms each.
    assert any(abs(value - 0.15) < 1e-9 for value in sleep_calls)


def test_crawl_progress_names_each_server_when_multiple_are_configured(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.servers.append(
        ServerConfig(name="second", url="https://other.test/rest", api_key=Secret("key2"))
    )
    connection = connect(tmp_path / "slb.sqlite3")
    servers = {"lms": FakeSubsonic(), "second": FakeSubsonic()}
    lines: list[str] = []
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            FakeListenBrainz([]),
            servers,
            delay=0,
            out=lines.append,
        )
    finally:
        connection.close()

    assert any(line.startswith("  server 'lms': done:") for line in lines)
    assert any(line.startswith("  server 'second': done:") for line in lines)
    assert any(line.startswith("  server 'lms': note:") for line in lines)
    assert any(line.startswith("  server 'second': note:") for line in lines)


def test_an_empty_index_is_always_crawled(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz([]),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert server.crawls >= 1
    assert report.crawled is True


def test_unmatched_listens_are_recorded_not_scrobbled(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    unknown = [
        {
            "listened_at": 1_700_000_200,
            "track_metadata": {
                "track_name": "Not In The Library",
                "artist_name": "Nobody",
                "release_name": "Nowhere",
                "additional_info": {},
            },
        }
    ]
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(unknown),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        state = connection.execute("SELECT state, last_error FROM deliveries").fetchone()
    finally:
        connection.close()

    assert report.scrobbled == 0
    assert report.unmatched == {"not_owned": 1}
    assert server.scrobbles == []
    assert state["state"] == "unmatched"
    assert state["last_error"] == "not_owned"


def test_dry_run_matches_without_scrobbling(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(listens()),
            {"lms": server},
            delay=0,
            dry_run=True,
            out=lambda line: None,
        )
        deliveries = connection.execute("SELECT COUNT(*) AS n FROM deliveries").fetchone()["n"]
    finally:
        connection.close()

    assert report.matched == {"recording_mbid": 1, "artist+album+title": 1}
    assert report.scrobbled == 0
    assert server.scrobbles == []
    assert deliveries == 0


class FakePagedListenBrainz:
    def __init__(self: Any, listens: list[dict]) -> None:
        self._listens = sorted(listens, key=lambda item: item["listened_at"], reverse=True)
        self.calls = 0

    def validate_token(self: Any) -> str:
        return "gio"

    def get_listens(
        self: Any, *, user: str | None = None, count: int = 100, max_ts: int | None = None
    ) -> Any:
        self.calls += 1
        items = [item for item in self._listens if max_ts is None or item["listened_at"] < max_ts]
        return items[:count], len(items)


def many_listens(count: int) -> list[dict]:
    return [
        {
            "listened_at": 1_700_000_000 - index,
            "track_metadata": {
                "track_name": f"Song {index}",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {},
            },
        }
        for index in range(count)
    ]


def test_backfill_latest_imports_only_the_requested_count(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    lb_client = FakePagedListenBrainz(many_listens(250))
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            backfill=BackfillPolicy("latest", limit=100),
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert report.backfilled == 100
    assert report.stored == 100
    assert report.backfill_done is True


def test_backfill_all_walks_the_whole_history(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    lb_client = FakePagedListenBrainz(many_listens(250))
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            backfill=BackfillPolicy("all"),
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert report.backfilled == 250
    assert report.backfill_done is True


def test_backfill_is_not_repeated_on_the_next_run(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    lb_client = FakePagedListenBrainz(many_listens(250))
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            backfill=BackfillPolicy("latest", limit=100),
            out=lambda line: None,
        )
        second = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            out=lambda line: None,
        )
        stored = connection.execute("SELECT COUNT(*) AS n FROM listens").fetchone()["n"]
    finally:
        connection.close()

    assert second.backfilled == 0
    assert second.backfill_done is True
    assert stored == 100


def test_backfill_can_be_escalated_from_latest_to_all(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    lb_client = FakePagedListenBrainz(many_listens(250))
    try:
        migrate(connection)
        first = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            backfill=BackfillPolicy("latest", limit=100),
            out=lambda line: None,
        )
        second = run_sync(
            config,
            connection,
            lb_client,
            {"lms": server},
            page_size=100,
            delay=0,
            dry_run=True,
            backfill=BackfillPolicy("all"),
            out=lambda line: None,
        )
        total = connection.execute("SELECT COUNT(*) AS n FROM listens").fetchone()["n"]
    finally:
        connection.close()

    assert first.backfilled == 100
    assert second.backfilled == 150
    assert total == 250


def test_log_deliveries_logs_excluded_sources(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path)
    config.servers[0].exclude_sources = ["LMS"]
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    excluded_listen = {
        "listened_at": 1_700_000_000,
        "track_metadata": {
            "track_name": "Song One",
            "artist_name": "Artist",
            "release_name": "Album",
            "additional_info": {"listening_from": "LMS"},
        },
    }
    try:
        migrate(connection)
        record = parse_listen(excluded_listen)
        assert record is not None
        store_listens(connection, [record])
        with caplog.at_level(logging.INFO, logger="slb.sync"):
            report = run_delivery(
                config,
                connection,
                {"lms": server},
                delay=0,
                log_deliveries=True,
                out=lambda line: None,
            )
    finally:
        connection.close()

    assert report.skipped == 1
    assert report.scrobbled == 0
    assert server.scrobbles == []
    assert "skipped excluded source on 'lms': 'Song One' by 'Artist' (sources: lms)" in caplog.text


def test_listens_from_an_excluded_source_are_skipped(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    cfg_server = config.servers[0]
    cfg_server.exclude_sources = ["LMS"]
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    mixed = [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"listening_from": "LMS"},
            },
        },
        {
            "listened_at": 1_700_000_100,
            "track_metadata": {
                "track_name": "Song Two",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"submission_client": "listenbrainz-mpd"},
            },
        },
    ]
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(mixed),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        states = {
            row["state"]: row["n"]
            for row in connection.execute(
                "SELECT state, COUNT(*) AS n FROM deliveries GROUP BY state"
            )
        }
    finally:
        connection.close()

    assert report.skipped == 1
    assert report.scrobbled == 1
    assert states == {"skipped": 1, "delivered": 1}
    assert server.scrobbles == [[("11", 1_700_000_100)]]


def test_detected_flavour_derives_exclude_sources(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FlavourFakeSubsonic(config.servers[0], detected_type="lms")
    mixed = [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"listening_from": "LMS"},
            },
        },
        {
            "listened_at": 1_700_000_100,
            "track_metadata": {
                "track_name": "Song Two",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"submission_client": "listenbrainz-mpd"},
            },
        },
    ]
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(mixed),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert server.pings == 1
    assert report.skipped == 1
    assert report.scrobbled == 1
    assert server.scrobbles == [[("11", 1_700_000_100)]]


def test_explicit_empty_exclude_sources_disables_flavour_default(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.servers[0].exclude_sources = []
    connection = connect(tmp_path / "slb.sqlite3")
    server = FlavourFakeSubsonic(config.servers[0], detected_type="lms")
    mixed = [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"listening_from": "LMS"},
            },
        },
        {
            "listened_at": 1_700_000_100,
            "track_metadata": {
                "track_name": "Song Two",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"submission_client": "listenbrainz-mpd"},
            },
        },
    ]
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(mixed),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert report.skipped == 0
    assert report.scrobbled == 2
    assert len(server.scrobbles[0]) == 2


def test_configured_kind_overrides_detected_flavour_default(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.servers[0].kind = "navidrome"
    connection = connect(tmp_path / "slb.sqlite3")
    server = FlavourFakeSubsonic(config.servers[0], detected_type="lms")
    mixed = [
        {
            "listened_at": 1_700_000_000,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"listening_from": "LMS"},
            },
        }
    ]
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(mixed),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    # The explicit kind wins: its marker is "navidrome", so an LMS listen is not excluded.
    assert report.skipped == 0
    assert report.scrobbled == 1


def test_scrobbles_are_batched(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.adapter.batch_size = 1
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            FakeListenBrainz(listens()),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert server.scrobbles == [[("10", 1_700_000_000)], [("11", 1_700_000_100)]]


def test_run_delivery_processes_stored_listens_without_listenbrainz(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    try:
        migrate(connection)
        records = [record for record in (parse_listen(item) for item in listens()) if record]
        store_listens(connection, records)
        first = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        second = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert first.scrobbled == 2
    assert second.scrobbled == 0
    assert server.scrobbles == [[("10", 1_700_000_000), ("11", 1_700_000_100)]]
    assert server.crawls == 1


def test_log_only_matches_and_logs_without_scrobbling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = make_config(tmp_path)
    config.adapter.log_only = True
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    raw_listens = [
        *listens(),
        {
            "listened_at": 1_700_000_200,
            "track_metadata": {
                "track_name": "Not In The Library",
                "artist_name": "Nobody",
                "release_name": "Nowhere",
                "additional_info": {},
            },
        },
    ]
    try:
        migrate(connection)
        records = [record for record in (parse_listen(item) for item in raw_listens) if record]
        store_listens(connection, records)
        with caplog.at_level(logging.INFO, logger="slb.sync"):
            first = run_delivery(
                config,
                connection,
                {"lms": server},
                delay=0,
                out=lambda line: None,
            )
        second = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        states = {
            row["state"]: row["n"]
            for row in connection.execute(
                "SELECT state, COUNT(*) AS n FROM deliveries GROUP BY state"
            )
        }
    finally:
        connection.close()

    assert first.scrobbled == 0
    assert first.logged == 3
    assert first.matched == {"recording_mbid": 1, "artist+album+title": 1}
    assert first.unmatched == {"not_owned": 1}
    assert second.logged == 0
    assert server.scrobbles == []
    assert states == {"logged": 3}
    assert "log-only: would scrobble 'Song One' by 'Artist'" in caplog.text
    assert "log-only: unmatched [not_owned] on 'lms': 'Not In The Library'" in caplog.text


def test_disabled_server_is_not_crawled_or_scrobbled(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.servers.append(
        ServerConfig(
            name="disabled",
            url="https://other.test/rest",
            api_key=Secret("key2"),
            enabled=False,
        )
    )
    connection = connect(tmp_path / "slb.sqlite3")
    enabled_server = FakeSubsonic()
    disabled_server = FakeSubsonic()
    try:
        migrate(connection)
        report = run_sync(
            config,
            connection,
            FakeListenBrainz(listens()),
            {"lms": enabled_server, "disabled": disabled_server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert report.scrobbled == 2
    assert enabled_server.scrobbles == [[("10", 1_700_000_000), ("11", 1_700_000_100)]]
    assert disabled_server.scrobbles == []
    assert disabled_server.crawls == 0


def _echo_listen(
    listened_at: int = 1_700_000_000,
    *,
    recording_mbid: str = "rec-1",
    release_name: str = "Album Deluxe",
    track_name: str = "Song One",
) -> dict:
    return {
        "listened_at": listened_at,
        "track_metadata": {
            "track_name": track_name,
            "artist_name": "Artist",
            "release_name": release_name,
            "additional_info": {"recording_mbid": recording_mbid},
        },
    }


def test_ledger_echo_is_skipped_when_identity_changed(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    original = listens()[0]
    echo = _echo_listen()
    distinct = _echo_listen(
        track_name="Song Two",
        recording_mbid="rec-2",
        release_name="Album",
    )
    try:
        migrate(connection)
        first = run_sync(
            config,
            connection,
            FakeListenBrainz([original]),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        second = run_sync(
            config,
            connection,
            FakeListenBrainz([echo, distinct]),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        states = {
            (row["release"], row["state"], row["last_error"]): row["n"]
            for row in connection.execute(
                "SELECT l.release, d.state, d.last_error, COUNT(*) AS n "
                "FROM listens l JOIN deliveries d ON d.listen_id = l.id "
                "WHERE d.server_id = 'lms' GROUP BY l.release, d.state, d.last_error"
            )
        }
    finally:
        connection.close()

    assert first.scrobbled == 1
    assert second.echoes == 1
    assert second.scrobbled == 1
    assert server.scrobbles == [
        [("10", 1_700_000_000)],
        [("11", 1_700_000_000)],
    ]
    assert states == {
        ("Album", "delivered", None): 2,
        ("Album Deluxe", "skipped", "ledger echo"): 1,
    }


def test_ledger_echo_is_per_server(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    lms_server = FakeSubsonic()
    other_server = FakeSubsonic()
    original = listens()[0]
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            FakeListenBrainz([original]),
            {"lms": lms_server},
            delay=0,
            out=lambda line: None,
        )
        original_id = connection.execute(
            "SELECT id FROM listens WHERE recording_mbid = 'rec-1' AND release = 'Album'"
        ).fetchone()["id"]
        # Pretend the second server already classified the original listen as not for it,
        # so it has no delivered row for the echo key.
        connection.execute(
            "INSERT INTO deliveries "
            "(listen_id, server_id, state, last_error, attempts, updated_at) "
            "VALUES (?, 'other', 'skipped', 'excluded source', 1, 1)",
            (original_id,),
        )
        config.servers.append(
            ServerConfig(name="other", url="https://other.test/rest", api_key=Secret("key2"))
        )
        second = run_sync(
            config,
            connection,
            FakeListenBrainz([_echo_listen()]),
            {"lms": lms_server, "other": other_server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert second.echoes == 1
    assert second.scrobbled == 1
    assert lms_server.scrobbles == [[("10", 1_700_000_000)]]
    assert other_server.scrobbles == [[("10", 1_700_000_000)]]


def test_ledger_echo_is_not_triggered_without_recording_mbid(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    original = listens()[0]
    same_timestamp_no_mbid = {
        "listened_at": 1_700_000_000,
        "track_metadata": {
            "track_name": "Song Two",
            "artist_name": "Artist",
            "release_name": "Album",
            "additional_info": {},
        },
    }
    try:
        migrate(connection)
        run_sync(
            config,
            connection,
            FakeListenBrainz([original]),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        second = run_sync(
            config,
            connection,
            FakeListenBrainz([same_timestamp_no_mbid]),
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert second.echoes == 0
    assert second.scrobbled == 1


def test_search_only_matches_without_index_and_preserves_existing_index(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.adapter.search_only = True
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    now = int(time.time())
    try:
        migrate(connection)
        connection.execute(
            "INSERT INTO track_index "
            "(server_id, song_id, recording_mbid, release_mbid, title, folded_title, "
            " artist, album, folded_album, duration_s, last_seen_at) "
            "VALUES ('lms', '10', 'rec-1', 'rel-1', 'Song One', 'song one', "
            "'Artist', 'Album', 'album', 200, ?)",
            (now,),
        )
        connection.execute(
            "INSERT INTO crawl_state (server_id, last_full_crawl_at) VALUES ('lms', ?)",
            (now,),
        )
        store_listens(connection, [parse_listen(listens()[0])])
        report = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        tracks_before = [
            tuple(row)
            for row in connection.execute(
                "SELECT server_id, song_id, recording_mbid, release_mbid, title, "
                "folded_title, artist, album, folded_album, duration_s, last_seen_at "
                "FROM track_index ORDER BY song_id"
            )
        ]
        crawl_before = [
            tuple(row)
            for row in connection.execute(
                "SELECT server_id, last_full_crawl_at FROM crawl_state ORDER BY server_id"
            )
        ]

        # Switching back to indexed mode reuses the preserved fresh index without a crawl.
        config.adapter.search_only = False
        second_raw = {
            "listened_at": 1_700_000_010,
            "track_metadata": {
                "track_name": "Song One",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {"recording_mbid": "rec-1"},
            },
        }
        store_listens(connection, [parse_listen(second_raw)])
        second = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
    finally:
        connection.close()

    assert report.search_only is True
    assert report.crawled is False
    assert report.scrobbled == 1
    assert report.matched == {"recording_mbid": 1}
    assert server.crawls == 0
    assert server.search_calls == ["Song One"]
    assert server.scrobbles == [[("10", 1_700_000_000)], [("10", 1_700_000_010)]]
    assert tracks_before == [
        (
            "lms",
            "10",
            "rec-1",
            "rel-1",
            "Song One",
            "song one",
            "Artist",
            "Album",
            "album",
            200,
            now,
        )
    ]
    assert crawl_before == [("lms", now)]
    assert second.scrobbled == 1
    assert second.crawled is False
    assert server.crawls == 0
    assert server.search_calls == ["Song One"]


def test_search_only_does_not_crawl_missing_index_and_reports_ambiguity(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config.adapter.search_only = True
    connection = connect(tmp_path / "slb.sqlite3")

    class AmbiguousSearchSubsonic(FakeSubsonic):
        def search3(self: Any, query: str, *, song_count: int = 20, song_offset: int = 0) -> Any:
            self.search_calls.append(query)
            return [
                {
                    "id": "20",
                    "title": "Song One",
                    "musicBrainzId": "rec-x",
                    "artist": "Artist",
                    "album": "Other Album",
                },
                {
                    "id": "21",
                    "title": "Song One",
                    "musicBrainzId": "rec-y",
                    "artist": "Artist",
                    "album": "Another Album",
                },
            ]

    server = AmbiguousSearchSubsonic()
    try:
        migrate(connection)
        store_listens(connection, [parse_listen(listens()[0])])
        report = run_delivery(
            config,
            connection,
            {"lms": server},
            delay=0,
            out=lambda line: None,
        )
        track_count = connection.execute("SELECT COUNT(*) AS n FROM track_index").fetchone()["n"]
        crawl_count = connection.execute("SELECT COUNT(*) AS n FROM crawl_state").fetchone()["n"]
    finally:
        connection.close()

    assert report.unmatched == {"ambiguous": 1}
    assert report.scrobbled == 0
    assert server.crawls == 0
    assert server.search_calls == ["Song One"]
    assert track_count == 0
    assert crawl_count == 0


def test_run_poll_delivers_new_listens_and_stops(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    server = FakeSubsonic()
    stop = threading.Event()

    class PacedListenBrainz(FakeListenBrainz):
        def __init__(self: Any) -> None:
            super().__init__([])
            self.calls = 0

        def get_listens(
            self: Any, *, user: str | None = None, count: int = 100, max_ts: int | None = None
        ) -> Any:
            self.calls += 1
            if self.calls == 1:
                return [], 0
            if self.calls == 2:
                return [listens()[0]], 1
            stop.set()
            return [], 0

    lb_client = PacedListenBrainz()
    lines: list[str] = []
    try:
        migrate(connection)
        code = run_poll(
            config,
            connection,
            lb_client,
            {"lms": server},
            out=lines.append,
            stop_event=stop,
            poll_interval=0.01,
            retry_initial=0.01,
        )
    finally:
        connection.close()

    assert code == 0
    assert lb_client.calls == 3
    assert server.scrobbles == [[("10", 1_700_000_000)]]
    assert any("polling ListenBrainz every" in line for line in lines)
    assert any("listens: fetched 1, new 1" in line for line in lines)


def test_run_poll_backs_off_and_recovers_after_transient_error(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    connection = connect(tmp_path / "slb.sqlite3")
    stop = threading.Event()

    class FlakyListenBrainz(FakeListenBrainz):
        def __init__(self: Any) -> None:
            super().__init__([])
            self.calls = 0

        def get_listens(
            self: Any, *, user: str | None = None, count: int = 100, max_ts: int | None = None
        ) -> Any:
            self.calls += 1
            if self.calls == 1:
                raise ListenBrainzError("temporarily down")
            stop.set()
            return [], 0

    lb_client = FlakyListenBrainz()
    lines: list[str] = []
    try:
        migrate(connection)
        code = run_poll(
            config,
            connection,
            lb_client,
            {"lms": FakeSubsonic()},
            out=lines.append,
            stop_event=stop,
            poll_interval=0.001,
            retry_initial=0.001,
        )
    finally:
        connection.close()

    assert code == 0
    assert lb_client.calls == 2
    assert any("poll error: temporarily down" in line and "retrying in" in line for line in lines)
