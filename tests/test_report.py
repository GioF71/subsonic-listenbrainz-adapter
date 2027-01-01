from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from slb.cli import main
from slb.config import Config, Secret, ServerConfig
from slb.db import connect, migrate
from slb.report import build_report


def _listen(
    conn: sqlite3.Connection,
    identity: str,
    title: str,
    *,
    recording_mbid: str | None = None,
    release_mbid: str | None = None,
    album: str | None = "Album",
    artist: str = "Artist",
    sources: tuple[str, ...] = (),
) -> int:
    cursor = conn.execute(
        """
        INSERT INTO listens
            (identity, listened_at, recording_mbid, release_mbid, artist, title, release,
             raw, state, created_at, sources)
        VALUES (?, 1_700_000_000, ?, ?, ?, ?, ?, '{}', 'pending', 1_700_000_000, ?)
        """,
        (
            identity,
            recording_mbid,
            release_mbid,
            artist,
            title,
            album,
            json.dumps(list(sources)) if sources else None,
        ),
    )
    return int(cursor.lastrowid)


def _track(
    conn: sqlite3.Connection,
    song_id: str,
    title: str,
    *,
    recording_mbid: str | None = None,
    release_mbid: str | None = None,
    album: str = "Album",
    artist: str = "Artist",
) -> None:
    conn.execute(
        """
        INSERT INTO track_index
            (server_id, song_id, recording_mbid, release_mbid, title, folded_title,
             artist, album, folded_album, last_seen_at)
        VALUES ('lms', ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            song_id,
            recording_mbid,
            release_mbid,
            title,
            title.casefold(),
            artist,
            album,
            album.casefold(),
        ),
    )


def _delivery(
    conn: sqlite3.Connection, listen_id: int, state: str, error: str | None = None
) -> None:
    conn.execute(
        """
        INSERT INTO deliveries (listen_id, server_id, state, last_error, updated_at)
        VALUES (?, 'lms', ?, ?, 1)
        """,
        (listen_id, state, error),
    )


def _seed(conn: sqlite3.Connection) -> None:
    _track(conn, "10", "Song One", recording_mbid="rec-1", release_mbid="rel-1")
    _track(conn, "11", "Song Two", recording_mbid="rec-2", release_mbid="rel-1")
    _track(conn, "12", "Duplicate", recording_mbid="rec-3", release_mbid="rel-1")
    _track(conn, "13", "Duplicate", recording_mbid="rec-4", release_mbid="rel-1")

    by_mbid = _listen(conn, "a", "Song One", recording_mbid="rec-1")
    by_text = _listen(conn, "b", "Song Two")
    ambiguous = _listen(conn, "c", "Duplicate", album=None)
    not_owned = _listen(conn, "d", "Missing")
    skipped = _listen(conn, "e", "Song One", sources=("lms",))

    _delivery(conn, by_mbid, "delivered")
    _delivery(conn, by_text, "delivered")
    _delivery(conn, ambiguous, "unmatched", "ambiguous")
    _delivery(conn, not_owned, "unmatched", "not_owned")
    _delivery(conn, skipped, "skipped", "excluded source")


def test_build_report_shows_tiers_and_unmatched_reasons(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        _seed(connection)
        config = Config(
            state_dir=tmp_path,
            servers=[
                ServerConfig(
                    name="lms",
                    url="https://example.test/rest",
                    api_key=Secret("key"),
                    kind="lms",
                )
            ],
        )
        report = build_report(connection, config)
    finally:
        connection.close()

    assert report.stored == 5
    assert len(report.servers) == 1
    server = report.servers[0]
    assert server.indexed == 4
    assert server.matched == {"recording_mbid": 1, "artist+album+title": 1}
    assert server.unmatched == {"ambiguous": 1, "not_owned": 1}
    assert server.skipped == 1
    assert server.deliveries == {"delivered": 2, "skipped": 1, "unmatched": 2}

    lines = report.lines()
    assert lines[0] == "listens: 5 stored"
    assert "server 'lms': 4 tracks indexed, 5 stored listens" in lines
    assert "  matched: artist+album+title 1, recording_mbid 1" in lines
    assert "  unmatched: ambiguous 1, not_owned 1" in lines
    assert "  skipped: 1 (excluded source)" in lines
    assert "  deliveries: delivered 2, skipped 1, unmatched 2" in lines


def test_build_report_excludes_previously_skipped_rows_without_config(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        _track(connection, "10", "Song One", recording_mbid="rec-1")
        skipped = _listen(connection, "a", "Song One", sources=("other",))
        _listen(connection, "b", "Song One", recording_mbid="rec-1")
        _delivery(connection, skipped, "skipped", "excluded source")
        config = Config(
            state_dir=tmp_path,
            servers=[
                ServerConfig(name="lms", url="https://example.test/rest", api_key=Secret("key"))
            ],
        )
        report = build_report(connection, config)
    finally:
        connection.close()

    server = report.servers[0]
    assert server.skipped == 1
    assert server.matched == {"recording_mbid": 1}
    assert server.unmatched == {}


def test_build_report_counts_ledger_echoes_separately(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        _track(connection, "10", "Song One", recording_mbid="rec-1")
        original = _listen(connection, "a", "Song One", recording_mbid="rec-1")
        echo = _listen(connection, "b", "Song One", recording_mbid="rec-1", album="Album Deluxe")
        _delivery(connection, original, "delivered")
        _delivery(connection, echo, "skipped", "ledger echo")
        config = Config(
            state_dir=tmp_path,
            servers=[
                ServerConfig(name="lms", url="https://example.test/rest", api_key=Secret("key"))
            ],
        )
        report = build_report(connection, config)
    finally:
        connection.close()

    server = report.servers[0]
    assert server.echoes == 1
    assert server.skipped == 0
    assert "  echoes: 1 (ledger echo)" in report.lines()


def test_build_report_in_search_only_skips_index_and_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        _seed(connection)
        config = Config(
            state_dir=tmp_path,
            servers=[
                ServerConfig(
                    name="lms",
                    url="https://example.test/rest",
                    api_key=Secret("key"),
                    kind="lms",
                )
            ],
        )
        config.adapter.search_only = True
        monkeypatch.setattr(
            "slb.report.load_index",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("index loaded")),
        )
        report = build_report(connection, config)
    finally:
        connection.close()

    server = report.servers[0]
    assert server.search_only is True
    lines = report.lines()
    assert "server 'lms': search-only matching, 5 stored listens" in lines
    assert "  offline matching skipped (existing index preserved untouched)" in lines
    assert "  deliveries: delivered 2, skipped 1, unmatched 2" in lines


def test_build_report_skips_disabled_servers(tmp_path: Path) -> None:
    connection = connect(tmp_path / "slb.sqlite3")
    try:
        migrate(connection)
        _seed(connection)
        config = Config(
            state_dir=tmp_path,
            servers=[
                ServerConfig(
                    name="lms",
                    url="https://example.test/rest",
                    api_key=Secret("key"),
                    kind="lms",
                ),
                ServerConfig(
                    name="disabled",
                    url="https://other.test/rest",
                    api_key=Secret("key"),
                    enabled=False,
                ),
            ],
        )
        report = build_report(connection, config)
    finally:
        connection.close()

    assert [server.name for server in report.servers] == ["lms"]


def test_report_command_prints_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
state_dir = "{(tmp_path / "data").as_posix()}"

[[server]]
name = "lms"
url = "https://example.test/rest"
api_key = "k"
kind = "lms"
""",
        encoding="utf-8",
    )
    connection = connect(tmp_path / "data" / "slb.sqlite3")
    try:
        migrate(connection)
        _seed(connection)
    finally:
        connection.close()

    code = main(["--config", str(config_path), "report"])

    output = capsys.readouterr().out
    assert code == 0
    assert "listens: 5 stored" in output
    assert "unmatched: ambiguous 1, not_owned 1" in output


def test_report_command_on_an_empty_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'state_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")

    code = main(["--config", str(config_path), "report"])

    assert code == 0
    assert capsys.readouterr().out.strip() == "listens: 0 stored"
