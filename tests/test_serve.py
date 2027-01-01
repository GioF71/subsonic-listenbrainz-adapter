from __future__ import annotations

import logging
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from slb.config import (
    AdapterConfig,
    Config,
    IngressConfig,
    ListenBrainzConfig,
    Secret,
    ServerConfig,
)
from slb.serve import run_serve


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class FakeServeSubsonic:
    def __init__(self: Any, server: ServerConfig) -> None:
        self._server = server
        self.scrobbles: list[list[tuple[str, int]]] = []
        self.search_calls: list[str] = []
        self.crawls = 0
        self.pings = 0

    def ping(self: Any) -> dict:
        self.pings += 1
        return {}

    def flavour(self: Any) -> Any:
        return self._server.resolve_flavour()

    def get_album_list2(
        self: Any, *, list_type: str = "alphabeticalByName", size: int = 500, offset: int = 0
    ) -> Any:
        if offset == 0:
            self.crawls += 1
            return [{"id": "1", "name": "Album"}]
        return []

    def get_album(self: Any, album_id: str) -> Any:
        return {
            "id": album_id,
            "name": "Album",
            "musicBrainzId": "rel-1",
            "song": [
                {
                    "id": "10",
                    "title": "Song One",
                    "musicBrainzId": "rec-1",
                    "artist": "Artist",
                    "duration": 200,
                }
            ],
        }

    def search3(self: Any, query: str, *, song_count: int = 20, song_offset: int = 0) -> Any:
        self.search_calls.append(query)
        return self.get_album("1").get("song", [])

    def scrobble(self: Any, entries: list[tuple[str, int]], *, submission: bool = True) -> None:
        self.scrobbles.append(list(entries))

    def close(self: Any) -> None:
        return


def test_serve_accepts_a_listenbrainz_scrobble_and_delivers_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="slb.sync")
    port = free_port()
    server_config = ServerConfig(
        name="lms",
        url="https://example.test/rest",
        api_key=Secret("key"),
        exclude_sources=[],
    )
    config = Config(
        state_dir=tmp_path,
        ingress=IngressConfig(
            listen=f"127.0.0.1:{port}",
            protocol="listenbrainz",
            token=Secret("ingress-token"),
            username="gio",
        ),
        listenbrainz=ListenBrainzConfig(),
        adapter=AdapterConfig(yield_time=0, rate_limit=1000),
        servers=[server_config],
    )
    fake = FakeServeSubsonic(server_config)
    stop = threading.Event()
    lines: list[str] = []
    thread = threading.Thread(
        target=lambda: run_serve(
            config,
            out=lines.append,
            stop_event=stop,
            retry_interval=0.05,
            server_clients={"lms": fake},
        ),
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while not any("serving listenbrainz ingress" in line for line in lines):
            if time.monotonic() > deadline:
                raise AssertionError(f"server did not start: {lines!r}")
            time.sleep(0.02)

        payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1_700_000_000,
                    "track_metadata": {
                        "track_name": "Song One",
                        "artist_name": "Artist",
                        "release_name": "Album",
                        "additional_info": {"recording_mbid": "rec-1"},
                    },
                }
            ],
        }
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            response = client.post(
                "/1/submit-listens",
                headers={"Authorization": "Token ingress-token"},
                json=payload,
            )
            assert response.status_code == 200

        deadline = time.monotonic() + 3.0
        while not any("delivered 1 scrobble to Subsonic (lms 1)" in line for line in lines):
            if time.monotonic() > deadline:
                raise AssertionError(f"listen was not delivered: {lines!r}")
            time.sleep(0.02)
        assert fake.scrobbles == [[("10", 1_700_000_000)]]
        assert (
            "delivered scrobble to 'lms': 'Song One' by 'Artist' "
            "(album 'Album', at 1700000000) -> song 10"
        ) in caplog.text
    finally:
        stop.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()


def test_serve_log_only_logs_without_calling_scrobble(tmp_path: Path) -> None:
    port = free_port()
    server_config = ServerConfig(
        name="lms",
        url="https://example.test/rest",
        api_key=Secret("key"),
        exclude_sources=[],
    )
    config = Config(
        state_dir=tmp_path,
        ingress=IngressConfig(
            listen=f"127.0.0.1:{port}",
            protocol="listenbrainz",
            token=Secret("ingress-token"),
            username="gio",
        ),
        listenbrainz=ListenBrainzConfig(),
        adapter=AdapterConfig(yield_time=0, rate_limit=1000, log_only=True),
        servers=[server_config],
    )
    fake = FakeServeSubsonic(server_config)
    stop = threading.Event()
    lines: list[str] = []
    thread = threading.Thread(
        target=lambda: run_serve(
            config,
            out=lines.append,
            stop_event=stop,
            retry_interval=0.05,
            server_clients={"lms": fake},
        ),
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while not any("serving listenbrainz ingress" in line for line in lines):
            if time.monotonic() > deadline:
                raise AssertionError(f"server did not start: {lines!r}")
            time.sleep(0.02)

        payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1_700_000_000,
                    "track_metadata": {
                        "track_name": "Song One",
                        "artist_name": "Artist",
                        "release_name": "Album",
                        "additional_info": {"recording_mbid": "rec-1"},
                    },
                }
            ],
        }
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            response = client.post(
                "/1/submit-listens",
                headers={"Authorization": "Token ingress-token"},
                json=payload,
            )
            assert response.status_code == 200

        deadline = time.monotonic() + 3.0
        while not any("logged 1 (log-only, not delivered): lms 1" in line for line in lines):
            if time.monotonic() > deadline:
                raise AssertionError(f"listen was not logged: {lines!r}")
            time.sleep(0.02)
        assert fake.scrobbles == []
    finally:
        stop.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()


def test_serve_idle_does_not_ping_or_reload_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import slb.sync as sync_module

    load_calls: list[str] = []
    original_load_index = sync_module.load_index

    def counting_load_index(conn: sqlite3.Connection, server_name: Any) -> Any:
        load_calls.append(server_name)
        return original_load_index(conn, server_name)

    monkeypatch.setattr("slb.sync.load_index", counting_load_index)
    port = free_port()
    server_config = ServerConfig(
        name="lms",
        url="https://example.test/rest",
        api_key=Secret("key"),
        exclude_sources=[],
    )
    config = Config(
        state_dir=tmp_path,
        ingress=IngressConfig(
            listen=f"127.0.0.1:{port}",
            protocol="listenbrainz",
            token=Secret("ingress-token"),
            username="gio",
        ),
        listenbrainz=ListenBrainzConfig(),
        adapter=AdapterConfig(yield_time=0, rate_limit=1000),
        servers=[server_config],
    )
    fake = FakeServeSubsonic(server_config)
    stop = threading.Event()
    lines: list[str] = []
    thread = threading.Thread(
        target=lambda: run_serve(
            config,
            out=lines.append,
            stop_event=stop,
            retry_interval=0.01,
            server_clients={"lms": fake},
        ),
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while not fake.crawls:
            if time.monotonic() > deadline:
                raise AssertionError(f"initial crawl did not finish: {lines!r}")
            time.sleep(0.01)
        time.sleep(0.08)
        assert fake.pings == 1
        assert load_calls == []
        assert not any("fresh" in line and "index" in line for line in lines)

        first_payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1_700_000_000,
                    "track_metadata": {
                        "track_name": "Song One",
                        "artist_name": "Artist",
                        "release_name": "Album",
                        "additional_info": {"recording_mbid": "rec-1"},
                    },
                }
            ],
        }
        second_payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1_700_000_010,
                    "track_metadata": {
                        "track_name": "Song One",
                        "artist_name": "Artist",
                        "release_name": "Album",
                        "additional_info": {"recording_mbid": "rec-1"},
                    },
                }
            ],
        }
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            assert (
                client.post(
                    "/1/submit-listens",
                    headers={"Authorization": "Token ingress-token"},
                    json=first_payload,
                ).status_code
                == 200
            )
            deadline = time.monotonic() + 3.0
            while lines.count("delivered 1 scrobble to Subsonic (lms 1)") < 1:
                if time.monotonic() > deadline:
                    raise AssertionError(f"first listen was not delivered: {lines!r}")
                time.sleep(0.01)
            assert load_calls == ["lms"]
            assert fake.pings == 2

            assert (
                client.post(
                    "/1/submit-listens",
                    headers={"Authorization": "Token ingress-token"},
                    json=second_payload,
                ).status_code
                == 200
            )
            deadline = time.monotonic() + 3.0
            while lines.count("delivered 1 scrobble to Subsonic (lms 1)") < 2:
                if time.monotonic() > deadline:
                    raise AssertionError(f"second listen was not delivered: {lines!r}")
                time.sleep(0.01)
            assert load_calls == ["lms"]
            assert fake.pings == 3
    finally:
        stop.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()


def test_serve_search_only_uses_search_and_never_crawls(tmp_path: Path) -> None:
    port = free_port()
    server_config = ServerConfig(
        name="lms",
        url="https://example.test/rest",
        api_key=Secret("key"),
        exclude_sources=[],
    )
    config = Config(
        state_dir=tmp_path,
        ingress=IngressConfig(
            listen=f"127.0.0.1:{port}",
            protocol="listenbrainz",
            token=Secret("ingress-token"),
            username="gio",
        ),
        listenbrainz=ListenBrainzConfig(),
        adapter=AdapterConfig(yield_time=0, rate_limit=1000, search_only=True),
        servers=[server_config],
    )
    fake = FakeServeSubsonic(server_config)
    stop = threading.Event()
    lines: list[str] = []
    thread = threading.Thread(
        target=lambda: run_serve(
            config,
            out=lines.append,
            stop_event=stop,
            retry_interval=0.01,
            server_clients={"lms": fake},
        ),
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 3.0
        while not any("serving listenbrainz ingress" in line for line in lines):
            if time.monotonic() > deadline:
                raise AssertionError(f"server did not start: {lines!r}")
            time.sleep(0.02)
        time.sleep(0.05)
        assert fake.crawls == 0
        assert fake.pings == 0

        payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": 1_700_000_000,
                    "track_metadata": {
                        "track_name": "Song One",
                        "artist_name": "Artist",
                        "release_name": "Album",
                        "additional_info": {"recording_mbid": "rec-1"},
                    },
                }
            ],
        }
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            assert (
                client.post(
                    "/1/submit-listens",
                    headers={"Authorization": "Token ingress-token"},
                    json=payload,
                ).status_code
                == 200
            )
        deadline = time.monotonic() + 3.0
        while lines.count("delivered 1 scrobble to Subsonic (lms 1)") < 1:
            if time.monotonic() > deadline:
                raise AssertionError(f"listen was not delivered: {lines!r}")
            time.sleep(0.01)
        assert fake.crawls == 0
        assert fake.pings == 1
        assert fake.search_calls == ["Song One"]
        assert fake.scrobbles == [[("10", 1_700_000_000)]]
    finally:
        stop.set()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
