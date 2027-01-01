from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from slb.config import Secret, ServerConfig
from slb.subsonic import SubsonicAuthError, SubsonicClient


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> SubsonicClient:
    server = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        auth="apikey",
        api_key=Secret("key"),
    )
    return SubsonicClient(server, transport=httpx.MockTransport(handler))


def ok(**body: object) -> httpx.Response:
    return httpx.Response(
        200, json={"subsonic-response": {"status": "ok", "version": "1.16.0", **body}}
    )


def make_client_with(
    server: ServerConfig, handler: Callable[[httpx.Request], httpx.Response]
) -> SubsonicClient:
    return SubsonicClient(server, transport=httpx.MockTransport(handler))


def test_ping_sends_protocol_params_and_parses() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        seen["path"] = request.url.path
        return ok()

    with make_client(handler) as client:
        body = client.ping()

    assert body["status"] == "ok"
    assert seen["path"] == "/rest/ping.view"
    params = seen["params"]
    assert params["c"] == "slb-adapter"
    assert params["v"] == "1.16.0"
    assert params["f"] == "json"
    assert params["apiKey"] == "key"


def test_failed_status_maps_to_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "failed",
                    "error": {"code": 40, "message": "Wrong username or password"},
                }
            },
        )

    with make_client(handler) as client, pytest.raises(SubsonicAuthError) as excinfo:
        client.ping()

    assert excinfo.value.code == 40


def test_scrobble_sends_repeated_ids_and_millisecond_times() -> None:
    seen: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        seen["ids"] = params.get_list("id")
        seen["times"] = params.get_list("time")
        return ok()

    with make_client(handler) as client:
        client.scrobble([("42", 1_700_000_000), ("43", 1_700_000_100)])

    assert seen["ids"] == ["42", "43"]
    assert seen["times"] == ["1700000000000", "1700000100000"]


def test_ping_captures_flavour_root_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok(type="lms", serverVersion="0.22.0", openSubsonic=True)

    with make_client(handler) as client:
        client.ping()
        flavour = client.flavour()

    assert client.info.detected_type == "lms"
    assert client.info.server_version == "0.22.0"
    assert client.info.open_subsonic is True
    assert flavour.kind == "lms"
    assert flavour.kind_source == "detected"
    assert flavour.exclude_sources == ["LMS"]
    assert flavour.exclude_sources_derived is True


def test_explicit_kind_overrides_detected_type() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok(type="navidrome", serverVersion="0.54.0", openSubsonic=True)

    server = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        api_key=Secret("key"),
        kind="lms",
    )
    with make_client_with(server, handler) as client:
        client.ping()
        flavour = client.flavour()

    assert flavour.detected_type == "navidrome"
    assert flavour.kind == "lms"
    assert flavour.kind_source == "config"
    assert flavour.exclude_sources == ["LMS"]


def test_missing_flavour_root_fields_stay_generic() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok()

    with make_client(handler) as client:
        client.ping()
        flavour = client.flavour()

    assert client.info.detected_type is None
    assert flavour.kind is None
    assert flavour.exclude_sources == []
    assert flavour.warnings == []


def test_get_scan_status_returns_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/getScanStatus.view"
        return ok(scanStatus={"scanning": True, "count": 42})

    with make_client(handler) as client:
        status = client.get_scan_status()

    assert status == {"scanning": True, "count": 42}


def test_get_album_returns_songs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok(
            album={
                "id": "1",
                "name": "An Album",
                "musicBrainzId": "release-mbid",
                "song": [
                    {"id": "10", "title": "One", "musicBrainzId": "recording-1"},
                    {"id": "11", "title": "Two", "musicBrainzId": ""},
                ],
            }
        )

    with make_client(handler) as client:
        album = client.get_album("1")

    assert album["name"] == "An Album"
    assert len(album["song"]) == 2
    assert sum(1 for song in album["song"] if song["musicBrainzId"]) == 1
