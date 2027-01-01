"""Listen records and the text normalisation used to compare them with the index."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from typing import Any

# Typographic punctuation that survives NFKD; MusicBrainz and players disagree about it.
_TRANSLATIONS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
    }
)


def fold(text: str | None) -> str:
    """Case-, accent- and whitespace-insensitive form, used for every comparison."""
    if not text:
        return ""
    normalised = unicodedata.normalize("NFKD", text).translate(_TRANSLATIONS)
    stripped = "".join(char for char in normalised if not unicodedata.combining(char))
    return " ".join(stripped.casefold().split())


@dataclass(slots=True)
class ListenRecord:
    identity: str
    listened_at: int
    recording_mbid: str | None
    release_mbid: str | None
    artist: str
    title: str
    album: str | None
    duration_ms: int | None
    raw: str
    # "client" when the submitter sent the MBID, "mapped" when ListenBrainz resolved it.
    mbid_source: str | None = None
    # Every "who produced this listen" string it carries, case-folded.
    sources: tuple[str, ...] = ()


def _additional_info(raw: dict[str, Any]) -> dict[str, Any]:
    metadata = raw.get("track_metadata") or {}
    return metadata.get("additional_info") or {}


def listen_identity(raw: dict[str, Any]) -> str:
    """Stable identity: the timestamp plus whatever identifiers or text the listen carries."""
    metadata = raw.get("track_metadata") or {}
    info = _additional_info(raw)
    parts = (
        str(raw.get("listened_at") or ""),
        str(info.get("recording_mbid") or ""),
        fold(metadata.get("track_name")),
        fold(metadata.get("artist_name")),
        fold(metadata.get("release_name")),
    )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def parse_listen(raw: dict[str, Any]) -> ListenRecord | None:
    """Convert a ListenBrainz payload entry; ``None`` when it is unusable."""
    metadata = raw.get("track_metadata") or {}
    title = metadata.get("track_name")
    listened_at = raw.get("listened_at")
    if not title or not isinstance(listened_at, int):
        return None

    info = _additional_info(raw)
    mapping = metadata.get("mbid_mapping") or {}

    # ListenBrainz maps listens to MusicBrainz itself when the client sent no identifiers.
    # Those mappings are useful but can be wrong, so the provenance is recorded.
    direct = info.get("recording_mbid") or None
    mapped = mapping.get("recording_mbid") or None
    source = "client" if direct else ("mapped" if mapped else None)

    # A listen identifies its origin under different names depending on the submitter:
    # ListenBrainz itself, Multi-Scrobbler, a player, or the server's own exporter.
    sources = tuple(
        sorted(
            {
                str(info[field]).strip().casefold()
                for field in (
                    "submission_client",
                    "music_service",
                    "listening_from",
                    "media_player",
                )
                if info.get(field)
            }
        )
    )

    duration_ms = info.get("duration_ms")
    return ListenRecord(
        identity=listen_identity(raw),
        listened_at=listened_at,
        recording_mbid=(direct or mapped),
        release_mbid=(info.get("release_mbid") or mapping.get("release_mbid") or None),
        artist=str(metadata.get("artist_name") or ""),
        title=str(title),
        album=(metadata.get("release_name") or None),
        duration_ms=int(duration_ms) if isinstance(duration_ms, (int, float)) else None,
        raw=json.dumps(raw, separators=(",", ":"), sort_keys=True),
        mbid_source=source,
        sources=sources,
    )
