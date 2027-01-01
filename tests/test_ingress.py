from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from slb.config import AdapterConfig, Config, IngressConfig, Secret, ServerConfig
from slb.db import connect, migrate
from slb.ingress import IngressApp, IngressHTTPServer


def make_app(
    tmp_path: Path,
    *,
    protocol: str = "both",
    token: str = "ingress-token",
    log_only: bool = False,
    history_limit: int = 5,
) -> Any:
    config = Config(
        state_dir=tmp_path,
        ingress=IngressConfig(
            protocol=protocol,
            token=Secret(token),
            username="gio",
            history_limit=history_limit,
        ),
        adapter=AdapterConfig(yield_time=0, log_only=log_only),
        servers=[
            ServerConfig(name="lms", url="https://music.example.com/rest", api_key=Secret("key"))
        ],
    )
    connection = connect(tmp_path / "slb.sqlite3", check_same_thread=False)
    migrate(connection)
    notifications: list[int] = []
    app = IngressApp(config, connection, notify=lambda: notifications.append(1))
    return app, connection, notifications


def body(response: Any) -> dict:
    return json.loads(response.body.decode("utf-8"))


def lb_submit_payload(title: str = "Song One", listened_at: int = 1_700_000_000) -> dict:
    return {
        "listen_type": "single",
        "payload": [
            {
                "listened_at": listened_at,
                "track_metadata": {
                    "track_name": title,
                    "artist_name": "Artist",
                    "release_name": "Album",
                    "additional_info": {
                        "recording_mbid": "rec-1",
                        "submission_client": "multi-scrobbler",
                    },
                },
            }
        ],
    }


def lb_headers(token: str = "ingress-token") -> dict[str, str]:
    return {"Authorization": f"Token {token}", "Content-Type": "application/json"}


def test_listenbrainz_validate_submit_and_history(tmp_path: Path) -> None:
    app, connection, notifications = make_app(tmp_path)

    unauth = app.handle("GET", "/1/validate-token", {}, b"")
    assert unauth.status == 401

    invalid = app.handle("GET", "/1/validate-token", lb_headers("wrong"), b"")
    assert invalid.status == 401

    validated = app.handle("GET", "/1/validate-token", lb_headers(), b"")
    assert validated.status == 200
    assert body(validated)["valid"] is True
    assert body(validated)["user_name"] == "gio"

    now_playing = {
        "listen_type": "playing_now",
        "payload": [{"track_metadata": {"track_name": "Ignored", "artist_name": "A"}}],
    }
    accepted_now = app.handle(
        "POST",
        "/1/submit-listens",
        lb_headers(),
        json.dumps(now_playing).encode(),
    )
    assert accepted_now.status == 200
    assert connection.execute("SELECT COUNT(*) AS n FROM listens").fetchone()["n"] == 0

    accepted = app.handle(
        "POST",
        "/1/submit-listens",
        lb_headers(),
        json.dumps(lb_submit_payload()).encode(),
    )
    assert accepted.status == 200
    assert body(accepted) == {"status": "ok"}
    assert len(notifications) == 1

    second = lb_submit_payload("Song Two", 1_700_000_100)
    second["listen_type"] = "import"
    assert (
        app.handle("POST", "/1/submit-listens", lb_headers(), json.dumps(second).encode()).status
        == 200
    )

    history = app.handle("GET", "/1/user/gio/listens?count=10", lb_headers(), b"")
    assert history.status == 200
    payload = body(history)["payload"]
    assert [item["track_metadata"]["track_name"] for item in payload["listens"]] == [
        "Song Two",
        "Song One",
    ]
    assert payload["count"] == 2
    assert payload["latest_listen_ts"] == 1_700_000_100
    assert payload["oldest_listen_ts"] == 1_700_000_000

    older = app.handle(
        "GET",
        "/1/user/gio/listens?max_ts=1700000050&min_ts=1699999999",
        lb_headers(),
        b"",
    )
    assert [item["track_metadata"]["track_name"] for item in body(older)["payload"]["listens"]] == [
        "Song One"
    ]

    limited = app.handle("GET", "/1/user/gio/listens?count=1", lb_headers(), b"")
    assert len(body(limited)["payload"]["listens"]) == 1

    count = app.handle("GET", "/1/user/gio/listen-count", lb_headers(), b"")
    assert body(count)["payload"]["count"] == 2

    playing = app.handle("GET", "/1/user/gio/playing-now", lb_headers(), b"")
    assert body(playing)["payload"]["count"] == 0


def test_listenbrainz_submit_rejects_malformed_requests(tmp_path: Path) -> None:
    app, connection, _ = make_app(tmp_path)

    assert app.handle("POST", "/1/submit-listens", lb_headers(), b"not-json").status == 400

    for payload in (
        {"listen_type": "nope", "payload": [{}]},
        {"listen_type": "single", "payload": []},
        {"listen_type": "single", "payload": [{"track_metadata": {"track_name": "x"}}]},
        {
            "listen_type": "single",
            "payload": [
                {"listened_at": 1, "track_metadata": {"track_name": "x", "artist_name": 1}}
            ],
        },
    ):
        response = app.handle(
            "POST", "/1/submit-listens", lb_headers(), json.dumps(payload).encode()
        )
        assert response.status == 400

    assert connection.execute("SELECT COUNT(*) AS n FROM listens").fetchone()["n"] == 0


def test_maloja_serverinfo_auth_and_newscrobble(tmp_path: Path) -> None:
    app, connection, notifications = make_app(tmp_path)

    info = app.handle("GET", "/apis/mlj_1/serverinfo", {}, b"")
    assert info.status == 200
    info_body = body(info)
    assert info_body["versionstring"] == "3.2.0"
    assert info_body["version"] == [3, 2, 0]
    assert info_body["db_status"]["healthy"] is True

    rejected = app.handle("GET", "/apis/mlj_1/test?key=wrong", {}, b"")
    assert rejected.status == 401

    ok = app.handle("GET", "/apis/mlj_1/test?key=ingress-token", {}, b"")
    assert ok.status == 200
    assert body(ok) == {"status": "ok"}

    payload = {
        "key": "ingress-token",
        "title": "Maloja Song",
        "artists": ["Artist One", "Artist Two"],
        "album": "Some Album",
        "albumartists": ["Artist One"],
        "time": 1_700_000_200,
        "length": 215,
        "duration": 180,
    }
    accepted = app.handle(
        "POST",
        "/apis/mlj_1/newscrobble",
        {"Content-Type": "application/json"},
        json.dumps(payload).encode(),
    )
    assert accepted.status == 200
    accepted_body = body(accepted)
    assert accepted_body["status"] == "success"
    assert accepted_body["track"] == {
        "artists": ["Artist One", "Artist Two"],
        "title": "Maloja Song",
        "album": {"name": "Some Album", "artists": ["Artist One"]},
    }
    assert len(notifications) == 1

    row = connection.execute("SELECT * FROM listens").fetchone()
    raw = json.loads(row["raw"])
    assert raw["listened_at"] == 1_700_000_200
    metadata = raw["track_metadata"]
    assert metadata["track_name"] == "Maloja Song"
    assert metadata["artist_name"] == "Artist One, Artist Two"
    assert metadata["release_name"] == "Some Album"
    info = metadata["additional_info"]
    assert info["duration_ms"] == 215_000
    assert info["duration_played"] == 180
    assert info["artist_names"] == ["Artist One", "Artist Two"]
    assert info["release_artist_names"] == ["Artist One"]
    assert row["duration_ms"] == 215_000

    form = urlencode(
        [
            ("key", "ingress-token"),
            ("title", "Form Song"),
            ("artist", "Form Artist"),
            ("artist", "Guest"),
            ("time", "1700000300"),
        ]
    ).encode()
    form_response = app.handle(
        "POST",
        "/apis/mlj_1/newscrobble",
        {"Content-Type": "application/x-www-form-urlencoded"},
        form,
    )
    assert form_response.status == 200
    assert body(form_response)["track"]["artists"] == ["Form Artist", "Guest"]

    unauth = app.handle(
        "POST",
        "/apis/mlj_1/newscrobble",
        {"Content-Type": "application/json"},
        json.dumps({"title": "No Key", "artists": ["A"]}).encode(),
    )
    assert unauth.status == 401


def test_maloja_history_and_cross_protocol_conversion(tmp_path: Path) -> None:
    app, _, _ = make_app(tmp_path)

    # A ListenBrainz-originated listen can be read back as a Maloja scrobble.
    app.handle(
        "POST",
        "/1/submit-listens",
        lb_headers(),
        json.dumps(lb_submit_payload("From LB", 1_700_000_000)).encode(),
    )
    maloja_payload = {
        "key": "ingress-token",
        "title": "From Maloja",
        "artists": ["Maloja Artist"],
        "album": "Maloja Album",
        "time": 1_700_086_400,
        "length": 240,
        "duration": 200,
    }
    app.handle(
        "POST",
        "/apis/mlj_1/newscrobble",
        {"Content-Type": "application/json"},
        json.dumps(maloja_payload).encode(),
    )

    first = app.handle("GET", "/apis/mlj_1/scrobbles?perpage=1&page=0", {}, b"")
    assert first.status == 200
    first_body = body(first)
    assert first_body["status"] == "success"
    assert first_body["pagination"]["next_page"] == "1"
    assert len(first_body["list"]) == 1
    newest = first_body["list"][0]
    assert newest["time"] == 1_700_086_400
    assert newest["track"]["artists"] == ["Maloja Artist"]
    assert newest["track"]["title"] == "From Maloja"
    assert newest["track"]["album"] == {
        "name": "Maloja Album",
        "artists": ["Maloja Artist"],
    }
    assert newest["track"]["length"] == 240
    assert newest["duration"] == 200

    second = app.handle("GET", "/apis/mlj_1/scrobbles?perpage=1&page=1", {}, b"")
    second_body = body(second)
    assert second_body["pagination"]["next_page"] is None
    oldest = second_body["list"][0]
    assert oldest["time"] == 1_700_000_000
    assert oldest["track"]["title"] == "From LB"
    assert oldest["track"]["artists"] == ["Artist"]
    assert oldest["track"]["album"]["name"] == "Album"

    # Maloja follows the date filter Multi-Scrobbler uses while checking duplicates.
    filtered = app.handle("GET", "/apis/mlj_1/scrobbles?from=2023/11/14&until=2023/11/14", {}, b"")
    titles = [item["track"]["title"] for item in body(filtered)["list"]]
    assert titles == ["From LB"]

    # A Maloja-originated listen is readable through the ListenBrainz history endpoint.
    history = app.handle("GET", "/1/user/gio/listens?count=10", lb_headers(), b"")
    titles_lb = [
        item["track_metadata"]["track_name"] for item in body(history)["payload"]["listens"]
    ]
    assert titles_lb == ["From Maloja", "From LB"]


def test_protocol_gating_and_healthz(tmp_path: Path) -> None:
    lb_app, lb_conn, _ = make_app(tmp_path / "lb", protocol="listenbrainz")
    health = lb_app.handle("GET", "/healthz", {}, b"")
    assert health.status == 200
    assert body(health)["protocol"] == "listenbrainz"
    assert lb_app.handle("GET", "/apis/mlj_1/serverinfo", {}, b"").status == 404
    lb_conn.close()

    maloja_app, maloja_conn, _ = make_app(tmp_path / "maloja", protocol="maloja")
    assert maloja_app.handle("GET", "/apis/mlj_1/serverinfo", {}, b"").status == 200
    assert maloja_app.handle("GET", "/1/validate-token", lb_headers(), b"").status == 404
    maloja_conn.close()


def test_http_server_roundtrip(tmp_path: Path) -> None:
    app, connection, notifications = make_app(tmp_path)
    server = IngressHTTPServer(("127.0.0.1", 0), app)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        port = server.server_address[1]
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as client:
            health = client.get("/healthz")
            assert health.status_code == 200
            response = client.post(
                "/1/submit-listens",
                headers=lb_headers(),
                json=lb_submit_payload(),
            )
            assert response.status_code == 200
            assert response.json() == {"status": "ok"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        connection.close()

    assert len(notifications) == 1


def test_log_only_ingress_logs_scrobbles_immediately(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app, connection, _ = make_app(tmp_path, log_only=True)
    caplog.set_level(logging.INFO, logger="slb.ingress")
    try:
        response = app.handle(
            "POST",
            "/1/submit-listens",
            lb_headers(),
            json.dumps(lb_submit_payload("Logged LB Song", 1_700_000_000)).encode(),
        )
        assert response.status == 200
        maloja = {
            "key": "ingress-token",
            "title": "Logged Maloja Song",
            "artists": ["Maloja Artist"],
            "time": 1_700_000_100,
        }
        assert (
            app.handle(
                "POST",
                "/apis/mlj_1/newscrobble",
                {"Content-Type": "application/json"},
                json.dumps(maloja).encode(),
            ).status
            == 200
        )
    finally:
        connection.close()

    assert "log-only listenbrainz scrobble: Artist - Logged LB Song" in caplog.text
    assert "log-only maloja scrobble: Maloja Artist - Logged Maloja Song" in caplog.text
    assert "source: multi-scrobbler" in caplog.text


def test_history_limit_caps_what_scrobblers_can_read(tmp_path: Path) -> None:
    app, connection, _ = make_app(tmp_path / "limited", history_limit=3)
    try:
        for index in range(6):
            response = app.handle(
                "POST",
                "/1/submit-listens",
                lb_headers(),
                json.dumps(lb_submit_payload(f"Song {index}", 1_700_000_000 + index)).encode(),
            )
            assert response.status == 200

        history = app.handle("GET", "/1/user/gio/listens?count=100", lb_headers(), b"")
        titles = [
            item["track_metadata"]["track_name"] for item in body(history)["payload"]["listens"]
        ]
        assert titles == ["Song 5", "Song 4", "Song 3"]

        maloja = app.handle("GET", "/apis/mlj_1/scrobbles?perpage=100", {}, b"")
        maloja_body = body(maloja)
        assert [item["track"]["title"] for item in maloja_body["list"]] == [
            "Song 5",
            "Song 4",
            "Song 3",
        ]
        assert maloja_body["pagination"]["next_page"] is None

        first = body(app.handle("GET", "/apis/mlj_1/scrobbles?perpage=1&page=0", {}, b""))
        assert first["pagination"]["next_page"] == "1"
        third = body(app.handle("GET", "/apis/mlj_1/scrobbles?perpage=1&page=2", {}, b""))
        assert third["pagination"]["next_page"] is None
        beyond = body(app.handle("GET", "/apis/mlj_1/scrobbles?perpage=1&page=3", {}, b""))
        assert beyond["list"] == []
    finally:
        connection.close()

    no_history, connection, _ = make_app(tmp_path / "disabled", history_limit=0)
    try:
        app_response = no_history.handle(
            "POST",
            "/1/submit-listens",
            lb_headers(),
            json.dumps(lb_submit_payload()).encode(),
        )
        assert app_response.status == 200
        assert (
            body(no_history.handle("GET", "/1/user/gio/listens", lb_headers(), b""))["payload"][
                "listens"
            ]
            == []
        )
        assert body(no_history.handle("GET", "/apis/mlj_1/scrobbles", {}, b""))["list"] == []
    finally:
        connection.close()
