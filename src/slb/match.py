"""Matching a listen against the local library index.

The rule that shapes everything here: a wrong scrobble is worse than a miss. Ambiguity is
reported, never guessed. Identifiers are tried strongest-first; text is a full triple
``(artist, album, title)`` when the listen has an album name, which it almost always does.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .models import ListenRecord, fold

HIGH = "high"
MEDIUM = "medium"


@dataclass(frozen=True, slots=True)
class IndexedTrack:
    song_id: str
    recording_mbid: str | None
    release_mbid: str | None
    title: str
    artist: str | None
    album: str | None
    duration_s: int | None

    @property
    def folded_title(self) -> str:
        return fold(self.title)

    @property
    def folded_artist(self) -> str:
        return fold(self.artist)

    @property
    def folded_album(self) -> str:
        return fold(self.album)


@dataclass(frozen=True, slots=True)
class Match:
    song_id: str
    tier: str
    confidence: str
    reason: str


@dataclass(frozen=True, slots=True)
class Outcome:
    match: Match | None
    reason: str  # "not_owned" | "ambiguous" when match is None


class ServerIndex:
    """In-memory lookup structures built from the crawled `track_index` rows."""

    def __init__(self, tracks: Iterable[IndexedTrack]) -> None:
        self.by_recording: dict[str, list[IndexedTrack]] = {}
        self.by_release_title: dict[tuple[str, str], list[IndexedTrack]] = {}
        self.by_artist_album_title: dict[tuple[str, str, str], list[IndexedTrack]] = {}
        self.by_artist_title: dict[tuple[str, str], list[IndexedTrack]] = {}
        self.size = 0

        for track in tracks:
            self.size += 1
            if track.recording_mbid:
                self.by_recording.setdefault(track.recording_mbid, []).append(track)
            if track.release_mbid:
                key = (track.release_mbid, track.folded_title)
                self.by_release_title.setdefault(key, []).append(track)
            if track.folded_artist and track.folded_title:
                self.by_artist_title.setdefault(
                    (track.folded_artist, track.folded_title), []
                ).append(track)
                if track.folded_album:
                    self.by_artist_album_title.setdefault(
                        (track.folded_artist, track.folded_album, track.folded_title), []
                    ).append(track)


def _agrees(listen: ListenRecord, track: IndexedTrack) -> bool:
    """Textual corroboration for an MBID the adapter did not get from the client.

    Players and taggers disagree about suffixes ("(feat. …)", remaster notes), so either the
    title or the album matching is enough. Still guards against a mapping that points
    somewhere unrelated.
    """
    if fold(listen.title) == track.folded_title:
        return True
    folded_album = fold(listen.album)
    return bool(folded_album) and folded_album == track.folded_album


def _prefer_album(candidates: Sequence[IndexedTrack], album: str | None) -> IndexedTrack | None:
    """Narrow candidates by album name; ``None`` when that does not decide."""
    if len(candidates) == 1:
        return candidates[0]
    folded_album = fold(album)
    if folded_album:
        narrowed = [track for track in candidates if track.folded_album == folded_album]
        if len(narrowed) == 1:
            return narrowed[0]
    return None


def match_listen(listen: ListenRecord, index: ServerIndex) -> Outcome:
    folded_title = fold(listen.title)
    folded_artist = fold(listen.artist)

    # 1. Recording MBID: exact, no heuristics. Several hits are copies of the same recording,
    #    which are equally correct for play counts.
    if listen.recording_mbid:
        candidates = index.by_recording.get(listen.recording_mbid, [])
        if listen.mbid_source == "mapped":
            # ListenBrainz resolved this MBID itself; it can be wrong, so require the title to
            # agree. Otherwise fall through to the text tiers, which may still find the track.
            candidates = [track for track in candidates if _agrees(listen, track)]
        if candidates:
            chosen = _prefer_album(candidates, listen.album)
            if chosen is None:
                # Deterministic fallback: a compilation copy is still the same recording.
                chosen = min(candidates, key=lambda track: track.song_id)
                return Outcome(
                    Match(chosen.song_id, "recording_mbid", MEDIUM, "duplicate recording"),
                    "",
                )
            return Outcome(Match(chosen.song_id, "recording_mbid", HIGH, "exact MBID"), "")

    # 2. Release MBID + title: the release pins the album version.
    if listen.release_mbid and folded_title:
        candidates = index.by_release_title.get((listen.release_mbid, folded_title), [])
        if candidates:
            chosen = _prefer_album(candidates, listen.album) or min(
                candidates, key=lambda track: track.song_id
            )
            return Outcome(Match(chosen.song_id, "release+title", HIGH, "exact release MBID"), "")

    # 3. Artist + album + title: the strongest text key, and album names are present on
    #    essentially every listen.
    if folded_artist and folded_title:
        folded_album = fold(listen.album)
        if folded_album:
            candidates = index.by_artist_album_title.get(
                (folded_artist, folded_album, folded_title), []
            )
            if candidates:
                chosen = min(candidates, key=lambda track: track.song_id)
                return Outcome(
                    Match(chosen.song_id, "artist+album+title", HIGH, "exact text triple"), ""
                )

        # 4. Artist + title: acceptable only when it identifies a single track. If several
        #    tracks share it and tier 3 did not resolve them, the album does not help either.
        candidates = index.by_artist_title.get((folded_artist, folded_title), [])
        if len(candidates) == 1:
            return Outcome(
                Match(candidates[0].song_id, "artist+title", MEDIUM, "unique text pair"), ""
            )
        if len(candidates) > 1:
            return Outcome(None, "ambiguous")

    return Outcome(None, "not_owned")
