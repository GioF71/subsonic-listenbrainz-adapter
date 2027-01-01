from __future__ import annotations

from typing import Any

from slb.models import fold, listen_identity, parse_listen


def raw_listen(**overrides: Any) -> dict:
    listen = {
        "listened_at": 1_700_000_000,
        "track_metadata": {
            "track_name": "Song",
            "artist_name": "Artist",
            "release_name": "Album",
            "additional_info": {},
        },
    }
    listen.update(overrides)
    return listen


def test_fold_is_case_accent_and_whitespace_insensitive() -> None:
    assert fold("Björk") == "bjork"
    assert fold("  The   Beatles ") == "the beatles"
    assert fold("Don\u2019t Stop") == "don't stop"
    assert fold("A\u2013B") == "a-b"
    assert fold(None) == ""


def test_identity_is_stable_and_case_insensitive() -> None:
    first = listen_identity(raw_listen())
    second = listen_identity(
        raw_listen(
            track_metadata={
                "track_name": "SONG",
                "artist_name": "artist",
                "release_name": "album",
                "additional_info": {},
            }
        )
    )
    assert first == second


def test_identity_changes_with_the_timestamp() -> None:
    assert listen_identity(raw_listen()) != listen_identity(raw_listen(listened_at=1_700_000_001))


def test_identity_changes_when_the_recording_differs() -> None:
    with_mbid = raw_listen(
        track_metadata={
            "track_name": "Song",
            "artist_name": "Artist",
            "release_name": "Album",
            "additional_info": {"recording_mbid": "rec-1"},
        }
    )
    assert listen_identity(with_mbid) != listen_identity(raw_listen())


def test_parse_listen_extracts_identifiers_and_text() -> None:
    record = parse_listen(
        raw_listen(
            track_metadata={
                "track_name": "Song",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {
                    "recording_mbid": "rec-1",
                    "release_mbid": "rel-1",
                    "duration_ms": 200_000,
                },
            }
        )
    )

    assert record is not None
    assert record.recording_mbid == "rec-1"
    assert record.release_mbid == "rel-1"
    assert record.album == "Album"
    assert record.duration_ms == 200_000


def test_parse_listen_rejects_unusable_entries() -> None:
    assert parse_listen({"listened_at": 1, "track_metadata": {}}) is None
    assert parse_listen({"track_metadata": {"track_name": "Song"}}) is None
    assert (
        parse_listen({"listened_at": "yesterday", "track_metadata": {"track_name": "Song"}}) is None
    )


def test_parse_listen_uses_listenbrainz_mapping_when_the_client_sends_nothing() -> None:
    record = parse_listen(
        raw_listen(
            track_metadata={
                "track_name": "Song",
                "artist_name": "Artist",
                "release_name": "Album",
                "additional_info": {},
                "mbid_mapping": {
                    "recording_mbid": "rec-mapped",
                    "release_mbid": "rel-mapped",
                },
            }
        )
    )

    assert record is not None
    assert record.recording_mbid == "rec-mapped"
    assert record.release_mbid == "rel-mapped"
    assert record.mbid_source == "mapped"


def test_parse_listen_prefers_the_client_identifier() -> None:
    record = parse_listen(
        raw_listen(
            track_metadata={
                "track_name": "Song",
                "artist_name": "Artist",
                "additional_info": {"recording_mbid": "rec-client"},
                "mbid_mapping": {"recording_mbid": "rec-mapped"},
            }
        )
    )

    assert record is not None
    assert record.recording_mbid == "rec-client"
    assert record.mbid_source == "client"


def test_parse_listen_collects_every_source_string() -> None:
    record = parse_listen(
        raw_listen(
            track_metadata={
                "track_name": "Song",
                "artist_name": "Artist",
                "additional_info": {
                    "submission_client": "multi-scrobbler",
                    "listening_from": "Music-Assistant",
                    "media_player": "MPD",
                },
            }
        )
    )

    assert record is not None
    assert record.sources == ("mpd", "multi-scrobbler", "music-assistant")


def test_parse_listen_without_sources() -> None:
    record = parse_listen(raw_listen())

    assert record is not None
    assert record.sources == ()


def test_parse_listen_ignores_non_numeric_duration() -> None:
    record = parse_listen(
        raw_listen(
            track_metadata={
                "track_name": "Song",
                "artist_name": "Artist",
                "additional_info": {"duration_ms": "unknown"},
            }
        )
    )

    assert record is not None
    assert record.duration_ms is None
