from __future__ import annotations

from pathlib import Path

import pytest

from slb.config import (
    ConfigError,
    Secret,
    ServerConfig,
    load_config,
    normalise_rest_url,
    parse_duration,
    parse_seconds,
)


def test_parse_duration_accepts_units() -> None:
    assert parse_duration("30s") == 30
    assert parse_duration("5m") == 300
    assert parse_duration("12h") == 43_200
    assert parse_duration("7d") == 604_800
    assert parse_duration(90) == 90


def test_parse_duration_rejects_garbage() -> None:
    with pytest.raises(ConfigError):
        parse_duration("soon")


def test_parse_seconds_accepts_milliseconds_and_fractional_values() -> None:
    assert parse_seconds("10ms") == pytest.approx(0.01)
    assert parse_seconds("1.5s") == pytest.approx(1.5)
    assert parse_seconds(0.25) == pytest.approx(0.25)
    with pytest.raises(ConfigError):
        parse_seconds("soon")


def test_normalise_rest_url() -> None:
    assert normalise_rest_url("https://music.example.com") == "https://music.example.com/rest"
    assert normalise_rest_url("https://music.example.com/") == "https://music.example.com/rest"
    assert (
        normalise_rest_url("https://music.example.com/lms/rest")
        == "https://music.example.com/lms/rest"
    )
    assert (
        normalise_rest_url("https://music.example.com/lms") == "https://music.example.com/lms/rest"
    )

    with pytest.raises(ConfigError):
        normalise_rest_url("music.example.com")


def test_secret_never_renders_itself() -> None:
    secret = Secret("hunter2")

    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)
    assert secret.reveal() == "hunter2"


def test_env_only_single_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)

    config = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "lb-token",
            "SUBSONIC_URL": "https://music.example.com/lms",
            "SUBSONIC_API_KEY": "sub-key",
        }
    )

    assert config.validate() == []
    assert config.config_path is None
    assert config.listenbrainz.token == Secret("lb-token")
    assert len(config.servers) == 1
    assert config.servers[0].name == "subsonic"
    assert config.servers[0].rest_url == "https://music.example.com/lms/rest"


def test_file_config_with_secret_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("file-key\n", encoding="utf-8")

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
state_dir = "{(tmp_path / "data").as_posix()}"

[listenbrainz]
poll_interval = "90s"

[[server]]
name = "lms"
url = "https://music.example.com/lms/rest"
auth = "apikey"
api_key_file = "{key_file.as_posix()}"
client_name = "slb-test"
""",
        encoding="utf-8",
    )

    config = load_config(path=config_path, env={})

    assert config.listenbrainz.poll_interval == 90
    assert len(config.servers) == 1
    assert config.servers[0].client_name == "slb-test"
    assert config.servers[0].api_key == Secret("file-key")
    assert config.db_path == tmp_path / "data" / "slb.sqlite3"


def test_environment_overrides_file_secret(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("file-key\n", encoding="utf-8")

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
[[server]]
name = "lms"
url = "https://music.example.com/lms/rest"
api_key_file = "{key_file.as_posix()}"
""",
        encoding="utf-8",
    )

    config = load_config(path=config_path, env={"SUBSONIC_API_KEY": "env-key"})

    assert config.servers[0].api_key == Secret("env-key")


def test_exclude_sources_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
exclude_sources = ["LMS", "navidrome"]
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert config.servers[0].exclude_sources == ["LMS", "navidrome"]

    from_env = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
            "SUBSONIC_EXCLUDE_SOURCES": "LMS, Navidrome",
        }
    )
    assert from_env.servers[0].exclude_sources == ["LMS", "Navidrome"]


def test_kind_derives_exclude_sources_only_when_absent() -> None:
    detected = ServerConfig(name="lms", url="https://music.example.com/rest")
    flavour = detected.resolve_flavour(detected_type="lms")
    assert flavour.kind == "lms"
    assert flavour.kind_source == "detected"
    assert flavour.exclude_sources == ["LMS"]
    assert flavour.exclude_sources_derived is True

    configured = ServerConfig(
        name="lms", url="https://music.example.com/rest", kind="LMS"
    ).resolve_flavour(detected_type="navidrome")
    assert configured.kind == "lms"
    assert configured.kind_source == "config"
    assert configured.exclude_sources == ["LMS"]

    overridden = ServerConfig(
        name="lms",
        url="https://music.example.com/rest",
        kind="lms",
        exclude_sources=["Custom"],
    ).resolve_flavour()
    assert overridden.exclude_sources == ["Custom"]
    assert overridden.exclude_sources_derived is False

    disabled = ServerConfig(
        name="lms", url="https://music.example.com/rest", kind="lms", exclude_sources=[]
    ).resolve_flavour()
    assert disabled.exclude_sources == []
    assert disabled.exclude_sources_derived is False


def test_unknown_kind_falls_back_to_generic_subsonic() -> None:
    server = ServerConfig(name="lms", url="https://music.example.com/rest", kind="typo")
    flavour = server.resolve_flavour(detected_type="lms")

    assert flavour.kind is None
    assert flavour.exclude_sources == []
    assert any("unknown kind" in warning for warning in flavour.warnings)


def test_kind_and_empty_exclude_sources_round_trip_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[[server]]
name = "lms"
url = "https://music.example.com/lms/rest"
api_key = "k"
kind = "lms"
exclude_sources = []
""",
        encoding="utf-8",
    )
    from_file = load_config(path=config_path, env={})
    assert from_file.servers[0].kind == "lms"
    assert from_file.servers[0].exclude_sources == []

    from_env = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
            "SUBSONIC_KIND": "Navidrome",
            "SUBSONIC_EXCLUDE_SOURCES": "",
        }
    )
    assert from_env.servers[0].kind == "navidrome"
    assert from_env.servers[0].exclude_sources == []


def test_exclude_sources_absent_stays_none(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert config.servers[0].kind is None
    assert config.servers[0].exclude_sources is None


def test_adapter_yield_time_accepts_milliseconds_and_numeric_values(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[adapter]
yield_time = "10ms"
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert config.adapter.yield_time == pytest.approx(0.01)

    config_path.write_text("[adapter]\nyield_time = 0.025\n", encoding="utf-8")
    config = load_config(path=config_path, env={})
    assert config.adapter.yield_time == pytest.approx(0.025)

    config_path.write_text("[adapter]\nyield_time = 0\n", encoding="utf-8")
    config = load_config(path=config_path, env={})
    assert config.adapter.yield_time == 0


def test_negative_adapter_yield_time_is_invalid(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[adapter]
yield_time = -0.1
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert any("yield_time" in problem for problem in config.validate())


def test_server_timeout_accepts_a_duration_string(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
timeout = "45s"
""",
        encoding="utf-8",
    )

    config = load_config(path=config_path, env={})

    assert config.servers[0].timeout == 45.0


def test_validate_reports_missing_token_and_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)

    problems = load_config(env={}).validate()

    assert any("token is required" in problem for problem in problems)
    assert any("at least one server" in problem for problem in problems)


def test_describe_redacts_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)

    config = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "lb-secret",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "sub-secret",
        }
    )

    described = str(config.describe())
    assert "lb-secret" not in described
    assert "sub-secret" not in described


def test_ingress_config_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[ingress]
listen = "0.0.0.0:9078"
protocol = "both"
history_limit = 3
token = "ingress-secret"
username = "gio"

[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
""",
        encoding="utf-8",
    )
    from_file = load_config(path=config_path, env={})
    assert from_file.ingress.listen == "0.0.0.0:9078"
    assert from_file.ingress.protocol == "both"
    assert from_file.ingress.token == Secret("ingress-secret")
    assert from_file.ingress.username == "gio"
    assert from_file.ingress.history_limit == 3
    assert from_file.validate() == []
    assert from_file.validate_serve() == []
    assert any(
        "listenbrainz: token is required" in problem for problem in from_file.validate_poll()
    )
    assert "ingress-secret" not in str(from_file.describe())

    from_env = load_config(
        env={
            "INGRESS_LISTEN": "127.0.0.1:9999",
            "INGRESS_PROTOCOL": "maloja",
            "INGRESS_TOKEN": "env-ingress",
            "INGRESS_HISTORY_LIMIT": "2",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
        }
    )
    assert from_env.ingress.listen == "127.0.0.1:9999"
    assert from_env.ingress.protocol == "maloja"
    assert from_env.ingress.token == Secret("env-ingress")
    assert from_env.ingress.history_limit == 2
    assert from_env.validate() == []
    assert from_env.validate_serve() == []


def test_serve_validation_does_not_require_listenbrainz_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config = load_config(
        env={
            "INGRESS_TOKEN": "ingress-secret",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
        }
    )
    assert config.validate() == []
    assert config.validate_serve() == []
    assert any("listenbrainz: token is required" in problem for problem in config.validate_poll())

    config.ingress.token = None
    problems = config.validate_serve()
    assert any("ingress: token is required" in problem for problem in problems)

    config.ingress.token = Secret("ingress-secret")
    config.ingress.protocol = "lastfm"
    config.ingress.listen = "not-an-address"
    config.ingress.history_limit = -1
    problems = config.validate_serve()
    assert any("ingress.protocol" in problem for problem in problems)
    assert any("ingress.listen" in problem for problem in problems)
    assert any("ingress.history_limit" in problem for problem in problems)


def test_poll_validation_does_not_require_ingress_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "lb-secret",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
        }
    )
    assert config.validate() == []
    assert config.validate_poll() == []
    assert any("ingress: token is required" in problem for problem in config.validate_serve())


def test_server_proxy_url_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[listenbrainz]
token = "t"

[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
proxy_url = "http://proxy:8080/"
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert config.servers[0].proxy_url == "http://proxy:8080"
    assert config.describe()["servers"][0]["proxy_url"] == "http://proxy:8080"
    assert config.validate_poll() == []

    config.servers[0].proxy_url = "not-a-url"
    assert any(
        "proxy_url must start with http:// or https://" in problem
        for problem in config.validate_poll()
    )

    from_env = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
            "SUBSONIC_PROXY_URL": "http://proxy:9000/",
        }
    )
    assert from_env.servers[0].proxy_url == "http://proxy:9000"


def test_parse_listen_address_shapes() -> None:
    from slb.config import parse_listen_address

    assert parse_listen_address("127.0.0.1:9078") == ("127.0.0.1", 9078)
    assert parse_listen_address("0.0.0.0:80") == ("0.0.0.0", 80)
    assert parse_listen_address("9078") == ("127.0.0.1", 9078)
    assert parse_listen_address("[::1]:9078") == ("::1", 9078)

    for invalid in ("", "host", ":9078", "host:0", "host:70000", "host:abc"):
        with pytest.raises(ConfigError):
            parse_listen_address(invalid)


def test_adapter_log_only_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[adapter]
log_only = true

[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
""",
        encoding="utf-8",
    )
    from_file = load_config(path=config_path, env={})
    assert from_file.adapter.log_only is True
    assert from_file.describe()["adapter"]["log_only"] is True

    overridden = load_config(path=config_path, env={"SLB_LOG_ONLY": "false"})
    assert overridden.adapter.log_only is False

    from_env = load_config(
        env={
            "SLB_LOG_ONLY": "true",
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
        }
    )
    assert from_env.adapter.log_only is True

    with pytest.raises(ConfigError, match="log_only"):
        load_config(
            env={
                "SLB_LOG_ONLY": "maybe",
                "LISTENBRAINZ_TOKEN": "t",
                "SUBSONIC_URL": "https://music.example.com",
                "SUBSONIC_API_KEY": "k",
            }
        )


def test_adapter_search_only_from_file_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[adapter]
search_only = true

[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"
""",
        encoding="utf-8",
    )
    from_file = load_config(path=config_path, env={})
    assert from_file.adapter.search_only is True
    assert from_file.describe()["adapter"]["search_only"] is True

    overridden = load_config(path=config_path, env={"SLB_SEARCH_ONLY": "false"})
    assert overridden.adapter.search_only is False

    from_env = load_config(
        env={
            "SLB_SEARCH_ONLY": "true",
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
        }
    )
    assert from_env.adapter.search_only is True

    with pytest.raises(ConfigError, match="search_only"):
        load_config(
            env={
                "SLB_SEARCH_ONLY": "maybe",
                "LISTENBRAINZ_TOKEN": "t",
                "SUBSONIC_URL": "https://music.example.com",
                "SUBSONIC_API_KEY": "k",
            }
        )


def test_server_enabled_defaults_true_and_can_be_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("slb.config.find_config_path", lambda env: None)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[listenbrainz]
token = "t"

[[server]]
name = "lms"
url = "https://music.example.com/rest"
api_key = "k"

[[server]]
name = "navidrome"
url = "https://navidrome.example.com/rest"
enabled = false
""",
        encoding="utf-8",
    )
    config = load_config(path=config_path, env={})
    assert config.servers[0].enabled is True
    assert config.servers[1].enabled is False
    assert [server.name for server in config.enabled_servers] == ["lms"]
    # A disabled server is skipped, including its missing credentials.
    assert config.validate() == []
    described = config.describe()
    assert described["servers"][0]["enabled"] is True
    assert described["servers"][1]["enabled"] is False

    config.servers[0].enabled = False
    assert any("at least one server must be enabled" in problem for problem in config.validate())

    from_env = load_config(
        env={
            "LISTENBRAINZ_TOKEN": "t",
            "SUBSONIC_URL": "https://music.example.com",
            "SUBSONIC_API_KEY": "k",
            "SUBSONIC_ENABLED": "false",
        }
    )
    assert from_env.servers[0].enabled is False
    assert from_env.enabled_servers == []

    with pytest.raises(ConfigError, match="SUBSONIC_ENABLED"):
        load_config(
            env={
                "LISTENBRAINZ_TOKEN": "t",
                "SUBSONIC_URL": "https://music.example.com",
                "SUBSONIC_API_KEY": "k",
                "SUBSONIC_ENABLED": "sometimes",
            }
        )
