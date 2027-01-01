from __future__ import annotations

import httpx

from slb.config import ServerConfig
from slb.doctor import (
    _check_proxy,
    describe_flavour,
    summarise_listens,
    summarise_sources,
    summarise_text_fields,
)


def listen(
    recording_mbid: str | None = None,
    *,
    release: str | None = None,
    track: str | None = None,
    artist_mbids: list[str] | None = None,
    duration: int | None = None,
    tracknumber: int | None = None,
    release_name: str | None = None,
    source: str | None = None,
) -> dict:
    info: dict = {}
    if recording_mbid is not None:
        info["recording_mbid"] = recording_mbid
    if release is not None:
        info["release_mbid"] = release
    if track is not None:
        info["track_mbid"] = track
    if artist_mbids is not None:
        info["artist_mbids"] = artist_mbids
    if duration is not None:
        info["duration_ms"] = duration
    if tracknumber is not None:
        info["tracknumber"] = tracknumber
    if source is not None:
        info["music_service"] = source

    metadata: dict = {
        "track_name": "a title",
        "artist_name": "an artist",
        "additional_info": info,
    }
    if release_name is not None:
        metadata["release_name"] = release_name
    return {"track_metadata": metadata}


def mapped_listen(
    recording_mbid: str, *, release: str | None = None, source: str | None = None
) -> dict:
    item = listen(None, source=source)
    mapping = {"recording_mbid": recording_mbid}
    if release is not None:
        mapping["release_mbid"] = release
    item["track_metadata"]["mbid_mapping"] = mapping
    return item


def test_summarise_listens_reports_client_and_mapped_identifiers() -> None:
    listens = [
        listen("r1", release="rel1"),
        mapped_listen("r2", release="rel2"),
        listen(None),
    ]

    assert summarise_listens([]) == "no listens sampled"
    assert summarise_listens(listens) == (
        "3 sampled — recording_mbid 2 (client 1, LB-mapped 1), release_mbid 2, duration_ms 0"
    )


def test_summarise_text_fields_reports_fallback_material() -> None:
    listens = [
        listen(None, release_name="Album A", duration=200_000),
        listen(None, tracknumber=3),
        listen(None),
    ]

    assert summarise_text_fields([]) == "no listens sampled"
    assert summarise_text_fields(listens) == (
        "3 sampled — release_name 1, duration_ms 1, tracknumber 1"
    )


def test_summaries_tolerate_missing_metadata() -> None:
    empty = [{}, {"track_metadata": {}}]

    assert summarise_listens(empty) == (
        "2 sampled — recording_mbid 0 (client 0, LB-mapped 0), release_mbid 0, duration_ms 0"
    )
    assert summarise_text_fields(empty) == (
        "2 sampled — release_name 0, duration_ms 0, tracknumber 0"
    )


def test_summarise_sources_reports_mbid_rate_per_source() -> None:
    listens = [
        listen("r1", source="listenbrainz"),
        listen("r2", source="listenbrainz"),
        listen(None, source="multi-scrobbler"),
        listen(None, source="multi-scrobbler"),
        listen(None),
    ]

    summary = summarise_sources(listens)

    assert "listenbrainz: 2 (100% mbid)" in summary
    assert "multi-scrobbler: 2 (0% mbid)" in summary
    assert "unknown: 1 (0% mbid)" in summary


def test_summarise_sources_limits_entries() -> None:
    listens = [listen(None, source=f"svc{i}") for i in range(5)]

    assert summarise_sources(listens, limit=2).count("mbid") == 2
    assert summarise_sources([]) == "no listens sampled"


def test_describe_flavour_shows_detection_and_derived_defaults() -> None:
    server = ServerConfig(name="lms", url="https://music.example.com/rest")
    flavour = server.resolve_flavour(
        detected_type="lms", server_version="0.22.0", open_subsonic=True
    )

    detail = describe_flavour(flavour)

    assert "type lms" in detail
    assert "version 0.22.0" in detail
    assert "openSubsonic true" in detail
    assert "kind lms (detected)" in detail
    assert "exclude_sources = [LMS] (default)" in detail


def test_describe_flavour_marks_configured_override_and_disabled_default() -> None:
    server = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        kind="lms",
        exclude_sources=[],
    )
    flavour = server.resolve_flavour(detected_type="navidrome")

    detail = describe_flavour(flavour)

    assert "type navidrome" in detail
    assert "kind lms (configured)" in detail
    assert "exclude_sources = [none]" in detail
    assert "(default)" not in detail


def test_describe_flavour_reports_unknown_kind() -> None:
    server = ServerConfig(name="lms", url="https://music.example.com/rest", kind="typo")
    flavour = server.resolve_flavour()

    detail = describe_flavour(flavour)

    assert "kind none (unknown configured kind 'typo')" in detail
    assert "exclude_sources = [none]" in detail


def test_proxy_probe_accepts_marker_matching_exclude_sources() -> None:
    server = ServerConfig(
        name="lms-shared",
        url="https://music.example.com/rest",
        proxy_url="http://proxy:8080",
        exclude_sources=["lms-shared"],
    )
    flavour = server.resolve_flavour()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/healthz"
        return httpx.Response(200, json={"ok": True, "marker": "LMS-SHARED"})

    check = _check_proxy(server, flavour, transport=httpx.MockTransport(handler))

    assert check.name == "server 'lms-shared' proxy"
    assert check.status == "ok"
    assert "matches exclude_sources" in check.detail


def test_proxy_probe_fails_when_marker_is_not_excluded() -> None:
    server = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        proxy_url="http://proxy:8080/",
        exclude_sources=["LMS"],
    )
    flavour = server.resolve_flavour()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "marker": "other-marker"})

    check = _check_proxy(server, flavour, transport=httpx.MockTransport(handler))

    assert check.status == "fail"
    assert "not in exclude_sources" in check.detail


def test_proxy_probe_reports_unreachable_and_bad_healthz() -> None:
    server = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        proxy_url="http://proxy:8080",
        exclude_sources=["lms"],
    )
    flavour = server.resolve_flavour()

    def network_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    down = _check_proxy(server, flavour, transport=httpx.MockTransport(network_error))
    assert down.status == "fail"
    assert "ConnectError" in down.detail

    def unhealthy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False})

    bad = _check_proxy(server, flavour, transport=httpx.MockTransport(unhealthy))
    assert bad.status == "fail"
    assert "ok=true" in bad.detail
