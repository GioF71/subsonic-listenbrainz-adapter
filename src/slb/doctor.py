"""Startup probes: the difference between "running" and "working".

The checks deliberately mirror the design's open questions, so a successful run also
documents the server's behaviour (song array, MBID presence, search semantics).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Config, ResolvedFlavour, ServerConfig
from .db import connect, migrate
from .listenbrainz import ListenBrainzClient, ListenBrainzError
from .log import redact_url
from .subsonic import SubsonicClient, SubsonicError

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

LISTEN_SAMPLE_SIZE = 100


def _additional_info(listen: dict[str, Any]) -> dict[str, Any]:
    metadata = listen.get("track_metadata") or {}
    return metadata.get("additional_info") or {}


def _mbid_mapping(listen: dict[str, Any]) -> dict[str, Any]:
    """ListenBrainz's own resolution of a listen that the client did not identify."""
    metadata = listen.get("track_metadata") or {}
    return metadata.get("mbid_mapping") or {}


def _recording_mbid(listen: dict[str, Any]) -> str | None:
    return _additional_info(listen).get("recording_mbid") or _mbid_mapping(listen).get(
        "recording_mbid"
    )


def _has_recording_mbid(listen: dict[str, Any]) -> bool:
    return bool(_recording_mbid(listen))


def summarise_listens(listens: Sequence[dict[str, Any]]) -> str:
    """Where identifiers come from; the client, or ListenBrainz's mapper."""
    total = len(listens)
    if not total:
        return "no listens sampled"

    direct = sum(1 for listen in listens if _additional_info(listen).get("recording_mbid"))
    mapped = sum(1 for listen in listens if _mbid_mapping(listen).get("recording_mbid"))
    effective = sum(1 for listen in listens if _has_recording_mbid(listen))
    release = sum(
        1
        for listen in listens
        if _additional_info(listen).get("release_mbid") or _mbid_mapping(listen).get("release_mbid")
    )
    duration = sum(1 for listen in listens if _additional_info(listen).get("duration_ms"))

    return (
        f"{total} sampled — recording_mbid {effective} (client {direct}, LB-mapped {mapped}), "
        f"release_mbid {release}, duration_ms {duration}"
    )


def summarise_text_fields(listens: Sequence[dict[str, Any]]) -> str:
    """The fallback material: what a listen offers when it carries no identifiers."""
    total = len(listens)
    if not total:
        return "no listens sampled"

    with_release_name = sum(
        1 for listen in listens if (listen.get("track_metadata") or {}).get("release_name")
    )
    duration = sum(1 for item in listens if _additional_info(item).get("duration_ms"))
    tracknumber = sum(1 for item in listens if _additional_info(item).get("tracknumber"))
    return (
        f"{total} sampled — release_name {with_release_name}, "
        f"duration_ms {duration}, tracknumber {tracknumber}"
    )


def _source_of(listen: dict[str, Any]) -> str:
    info = _additional_info(listen)
    return str(info.get("music_service") or info.get("submission_client") or "unknown")


def summarise_sources(listens: Sequence[dict[str, Any]], *, limit: int = 3) -> str:
    """MBID coverage per submitting service.

    MBID presence is a property of the client, not of the account.
    """
    if not listens:
        return "no listens sampled"

    buckets: dict[str, list[bool]] = {}
    for listen in listens:
        buckets.setdefault(_source_of(listen), []).append(_has_recording_mbid(listen))

    ordered = sorted(buckets.items(), key=lambda item: len(item[1]), reverse=True)[:limit]
    return ", ".join(
        f"{source}: {len(flags)} ({round(100 * sum(flags) / len(flags))}% mbid)"
        for source, flags in ordered
    )


def describe_flavour(flavour: ResolvedFlavour) -> str:
    """One line naming the advertised server root and every value derived from it."""
    parts = [
        f"type {flavour.detected_type or 'unknown'}",
        f"version {flavour.server_version or 'unknown'}",
    ]
    if flavour.open_subsonic is not None:
        parts.append(f"openSubsonic {'true' if flavour.open_subsonic else 'false'}")

    if flavour.kind:
        source = "configured" if flavour.kind_source == "config" else "detected"
        parts.append(f"kind {flavour.kind} ({source})")
    elif flavour.explicit_kind:
        parts.append(f"kind none (unknown configured kind {flavour.explicit_kind!r})")
    else:
        parts.append("kind none (generic Subsonic)")

    sources = ", ".join(flavour.exclude_sources) or "none"
    suffix = " (default)" if flavour.exclude_sources_derived else ""
    parts.append(f"exclude_sources = [{sources}]{suffix}")
    return ", ".join(parts)


@dataclass(slots=True)
class Check:
    name: str
    status: str
    detail: str = ""


def run_checks(config: Config) -> list[Check]:
    checks: list[Check] = []

    problems = config.validate()
    checks.append(
        Check(
            "config",
            FAIL if problems else OK,
            "; ".join(problems)
            if problems
            else (
                f"{config.config_path or 'environment only'}, "
                f"{len(config.enabled_servers)} enabled server(s)"
            ),
        )
    )

    checks.append(_check_state_dir(config))
    checks.append(_check_database(config))
    if config.listenbrainz.token:
        checks.extend(_check_listenbrainz(config))
    if config.ingress.token:
        checks.append(_check_ingress(config))
    if config.adapter.log_only:
        checks.append(
            Check(
                "log_only",
                OK,
                "enabled — listens are matched and logged, never scrobbled to the servers",
            )
        )
    if config.adapter.search_only:
        checks.append(
            Check(
                "search_only",
                OK,
                "enabled — matching via search3; crawl disabled and existing index preserved",
            )
        )

    for server in config.enabled_servers:
        checks.extend(_check_server(server))

    return checks


def _check_ingress(config: Config) -> Check:
    return Check(
        "ingress",
        OK,
        f"{config.ingress.protocol} on {config.ingress.listen} (token configured, "
        f"user {config.ingress.username})",
    )


def _check_state_dir(config: Config) -> Check:
    try:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        probe = config.state_dir / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check("state dir", FAIL, f"{config.state_dir}: {exc}")
    return Check("state dir", OK, str(config.state_dir))


def _check_database(config: Config) -> Check:
    try:
        connection = connect(config.db_path)
        try:
            version = migrate(connection)
        finally:
            connection.close()
    except (sqlite3.Error, OSError) as exc:
        return Check("database", FAIL, f"{config.db_path}: {exc}")
    return Check("database", OK, f"{config.db_path} (schema {version})")


def _check_listenbrainz(config: Config) -> list[Check]:
    if not config.listenbrainz.token:
        return [Check("listenbrainz", SKIP, "no token configured")]

    try:
        with ListenBrainzClient(config.listenbrainz) as client:
            user = client.validate_token()
            if not user:
                return [Check("listenbrainz", WARN, "token accepted but no user name returned")]

            suffix = (
                "" if config.listenbrainz.user else " (discovered; LISTENBRAINZ_USER not needed)"
            )
            checks = [Check("listenbrainz", OK, f"token valid for {user}{suffix}")]

            try:
                listens, _ = client.get_listens(user=user, count=LISTEN_SAMPLE_SIZE)
            except ListenBrainzError as exc:
                checks.append(Check("listenbrainz listens", WARN, str(exc)))
                return checks

            status = OK if any(_has_recording_mbid(listen) for listen in listens) else WARN
            checks.append(Check("listenbrainz ids", status, summarise_listens(listens)))
            checks.append(Check("listenbrainz fields", OK, summarise_text_fields(listens)))
            checks.append(Check("listenbrainz sources", OK, summarise_sources(listens)))
            return checks
    except ListenBrainzError as exc:
        return [Check("listenbrainz", FAIL, str(exc))]


def _check_server(server: ServerConfig) -> list[Check]:
    label = f"server {server.name!r}"
    checks: list[Check] = []

    try:
        with SubsonicClient(server) as client:
            try:
                client.ping()
            except SubsonicError as exc:
                return [Check(f"{label} ping", FAIL, str(exc))]
            checks.append(Check(f"{label} ping", OK, server.rest_url))

            flavour = client.flavour()
            detail = describe_flavour(flavour)
            if flavour.warnings:
                detail += " — " + "; ".join(flavour.warnings)
            checks.append(Check(f"{label} flavour", WARN if flavour.warnings else OK, detail))

            if server.proxy_url:
                checks.append(_check_proxy(server, flavour))

            try:
                extensions = client.get_extensions()
                names = ", ".join(str(ext.get("name", "?")) for ext in extensions)
                checks.append(Check(f"{label} extensions", OK, names or "none advertised"))
            except SubsonicError as exc:
                checks.append(Check(f"{label} extensions", WARN, str(exc)))

            try:
                albums = client.get_album_list2(size=500)
            except SubsonicError as exc:
                checks.append(Check(f"{label} album list", FAIL, str(exc)))
                return checks
            checks.append(
                Check(f"{label} album list", OK, f"{len(albums)} release(s) on the first page")
            )

            if not albums:
                checks.append(Check(f"{label} album detail", SKIP, "library is empty"))
                return checks

            checks.extend(_check_album_detail(client, label, str(albums[0].get("id", ""))))
            checks.append(_check_search_paging(client, label))
    except SubsonicError as exc:
        checks.append(Check(f"{label} ping", FAIL, str(exc)))

    return checks


def _check_proxy(
    server: ServerConfig,
    flavour: ResolvedFlavour,
    *,
    transport: httpx.BaseTransport | None = None,
) -> Check:
    label = f"server {server.name!r} proxy"
    url = f"{(server.proxy_url or '').rstrip('/')}/healthz"
    try:
        with httpx.Client(
            timeout=server.timeout,
            verify=server.verify_tls,
            transport=transport,
            headers={"User-Agent": f"{server.client_name}/0.1"},
        ) as client:
            response = client.get(url)
    except httpx.HTTPError as exc:
        return Check(
            label,
            FAIL,
            f"{redact_url(url)}: {exc.__class__.__name__}: {redact_url(str(exc))}",
        )

    if response.status_code != 200:
        return Check(label, FAIL, f"{redact_url(url)}: HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        return Check(label, FAIL, f"{redact_url(url)}: non-JSON response")
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return Check(label, FAIL, f"{redact_url(url)}: healthz did not report ok=true")
    marker = payload.get("marker")
    if not isinstance(marker, str) or not marker.strip():
        return Check(label, FAIL, f"{redact_url(url)}: healthz has no marker")
    marker = marker.strip()
    excluded = {source.casefold() for source in flavour.exclude_sources}
    if marker.casefold() in excluded:
        return Check(
            label,
            OK,
            f"marker {marker!r} matches exclude_sources {flavour.exclude_sources!r}",
        )
    return Check(
        label,
        FAIL,
        f"marker {marker!r} is not in exclude_sources {flavour.exclude_sources!r}; "
        "echoes would not be skipped",
    )


def _check_album_detail(client: SubsonicClient, label: str, album_id: str) -> list[Check]:
    try:
        album = client.get_album(album_id)
    except SubsonicError as exc:
        return [Check(f"{label} album detail", FAIL, str(exc))]

    songs = list(album.get("song") or [])
    if not songs:
        return [
            Check(
                f"{label} album detail",
                WARN,
                "getAlbum returned no 'song' array; the crawler would need getSong per track",
            )
        ]

    with_mbid = sum(1 for song in songs if song.get("musicBrainzId"))
    status = OK if with_mbid else WARN
    detail = f"{len(songs)} song(s), {with_mbid} with musicBrainzId"
    if not with_mbid:
        detail += "; exact MBID matching is unavailable, matching falls back to metadata"
    checks = [Check(f"{label} album detail", status, detail)]

    checks.append(_check_search(client, label, songs[0]))
    return checks


def _check_search_paging(client: SubsonicClient, label: str) -> Check:
    """An empty search3 query is the fast crawl path: one request per page of the library."""
    try:
        page = client.search3_page("", song_count=1, album_count=1)
    except SubsonicError as exc:
        return Check(f"{label} crawl", WARN, f"empty search3 query failed: {exc}")

    albums = len(page.get("album") or [])
    songs = len(page.get("song") or [])
    if albums or songs:
        return Check(
            f"{label} crawl",
            OK,
            "empty search3 query pages the library "
            f"({albums} album(s), {songs} song(s) in one request)",
        )
    return Check(
        f"{label} crawl",
        WARN,
        "empty search3 query returns nothing; the crawler falls back to getAlbumList2 + getAlbum",
    )


def _check_search(client: SubsonicClient, label: str, song: dict[str, Any]) -> Check:
    title = str(song.get("title") or "").strip()
    artist = str(song.get("artist") or song.get("displayArtist") or "").strip()
    if not title:
        return Check(f"{label} search3", SKIP, "sample song has no title")

    try:
        by_title = client.search3(title)
        by_both = client.search3(f"{artist} {title}") if artist else []
    except SubsonicError as exc:
        return Check(f"{label} search3", WARN, str(exc))

    detail = f"title-only: {len(by_title)} hit(s); 'artist title': {len(by_both)} hit(s)"
    if artist and by_title and not by_both:
        detail += " (confirms title-only matching)"
    return Check(f"{label} search3", OK if by_title else WARN, detail)


def print_checks(checks: list[Check], out: Callable[[str], None] = print) -> None:
    width = max((len(check.name) for check in checks), default=0)
    for check in checks:
        out(f"{check.name:<{width}}  {check.status:<4}  {check.detail}")


def has_failures(checks: list[Check]) -> bool:
    return any(check.status == FAIL for check in checks)
