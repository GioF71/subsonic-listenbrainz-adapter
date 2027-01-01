from __future__ import annotations

from slb.match import IndexedTrack, ServerIndex, match_listen
from slb.models import ListenRecord


def track(
    song_id: str,
    *,
    recording: str | None = None,
    release: str | None = None,
    title: str = "Song",
    artist: str = "Artist",
    album: str = "Album",
    duration: int = 200,
) -> IndexedTrack:
    return IndexedTrack(
        song_id=song_id,
        recording_mbid=recording,
        release_mbid=release,
        title=title,
        artist=artist,
        album=album,
        duration_s=duration,
    )


def listen(
    *,
    recording: str | None = None,
    release: str | None = None,
    title: str = "Song",
    artist: str = "Artist",
    album: str | None = "Album",
    mbid_source: str | None = None,
) -> ListenRecord:
    return ListenRecord(
        identity="id",
        listened_at=1_700_000_000,
        recording_mbid=recording,
        release_mbid=release,
        artist=artist,
        title=title,
        album=album,
        duration_ms=None,
        raw="{}",
        mbid_source=mbid_source,
    )


def index(*tracks: IndexedTrack) -> ServerIndex:
    return ServerIndex(tracks)


def test_mapped_mbid_must_agree_with_the_title() -> None:
    # ListenBrainz mapped this listen to a different recording: do not trust it blindly.
    outcome = match_listen(
        listen(recording="rec-x", title="Another Song", album=None, mbid_source="mapped"),
        index(track("10", recording="rec-x", title="Song")),
    )

    assert outcome.match is None
    assert outcome.reason in {"not_owned", "ambiguous"}


def test_mapped_mbid_accepts_album_agreement_when_titles_differ() -> None:
    # Players append "(feat. …)" to the title; the album still corroborates the mapping.
    outcome = match_listen(
        listen(
            recording="rec-x",
            title="Song (feat. Other)",
            album="Album",
            mbid_source="mapped",
        ),
        index(track("10", recording="rec-x", title="Song", album="Album")),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "10"


def test_mapped_mbid_with_an_agreeing_title_is_accepted() -> None:
    outcome = match_listen(
        listen(recording="rec-x", title="Song", album="Album", mbid_source="mapped"),
        index(track("10", recording="rec-x", title="Song", album="Album")),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "10"


def test_recording_mbid_is_exact() -> None:
    outcome = match_listen(
        listen(recording="rec-1"), index(track("10", recording="rec-1"), track("11", title="Other"))
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "10"
    assert outcome.match.tier == "recording_mbid"
    assert outcome.match.confidence == "high"


def test_duplicate_recording_prefers_the_matching_album() -> None:
    outcome = match_listen(
        listen(recording="rec-1", album="Compilation"),
        index(
            track("10", recording="rec-1", album="Album"),
            track("11", recording="rec-1", album="Compilation"),
        ),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "11"
    assert outcome.match.confidence == "high"


def test_release_mbid_plus_title() -> None:
    outcome = match_listen(
        listen(release="rel-2", album=None),
        index(track("10", release="rel-1"), track("11", release="rel-2")),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "11"
    assert outcome.match.tier == "release+title"


def test_artist_album_title_beats_a_same_titled_live_version() -> None:
    outcome = match_listen(
        listen(album="Live Album"),
        index(
            track("10", album="Album"),
            track("11", album="Live Album"),
        ),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "11"
    assert outcome.match.tier == "artist+album+title"
    assert outcome.match.confidence == "high"


def test_unique_artist_title_is_medium_confidence() -> None:
    outcome = match_listen(listen(album="Unknown Album"), index(track("10", title="Song")))

    assert outcome.match is not None
    assert outcome.match.song_id == "10"
    assert outcome.match.tier == "artist+title"
    assert outcome.match.confidence == "medium"


def test_same_titled_tracks_are_separated_by_album_not_by_guesswork() -> None:
    # Tier 3 (artist + album + title) resolves it; there is no tie to break.
    outcome = match_listen(
        listen(album="Live Album"),
        index(track("10", album="Album"), track("11", album="Live Album")),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "11"
    assert outcome.match.tier == "artist+album+title"
    assert outcome.match.confidence == "high"


def test_ambiguity_is_reported_not_guessed() -> None:
    outcome = match_listen(
        listen(album="Unknown Album"),
        index(track("10", album="Album"), track("11", album="Live Album")),
    )

    assert outcome.match is None
    assert outcome.reason == "ambiguous"


def test_unknown_track_is_not_owned() -> None:
    outcome = match_listen(listen(title="Missing"), index(track("10")))

    assert outcome.match is None
    assert outcome.reason == "not_owned"


def test_text_comparison_ignores_case_and_accents() -> None:
    outcome = match_listen(
        listen(artist="BJÖRK", title="Jóga", album="Homogenic"),
        index(track("10", artist="Björk", title="Joga", album="Homogenic")),
    )

    assert outcome.match is not None
    assert outcome.match.song_id == "10"
