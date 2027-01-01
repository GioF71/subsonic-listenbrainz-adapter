from __future__ import annotations

from pathlib import Path

import pytest

from slb.cli import main
from slb.config import Config, IngressConfig, Secret, ServerConfig, load_config
from slb.config_init import STARTER_CONFIG


def test_cli_defaults_to_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Config(
        ingress=IngressConfig(token=Secret("ingress-token")),
        servers=[ServerConfig(name="lms", url="https://example.test/rest", api_key=Secret("key"))],
    )
    called: list[Config] = []
    monkeypatch.setattr("slb.cli.load_config", lambda path=None: config)
    monkeypatch.setattr("slb.cli.setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr("slb.cli.run_serve", lambda current: called.append(current) or 0)

    assert main([]) == 0
    assert called == [config]


def test_config_init_writes_starter_config_with_safe_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "nested" / "config.toml"
    code = main(["config", "init", "--path", str(path)])

    output = capsys.readouterr().out
    assert code == 0
    assert f"wrote {path}" in output
    assert path.read_text(encoding="utf-8") == STARTER_CONFIG
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = load_config(path=path, env={})
    assert loaded.ingress.listen == "0.0.0.0:9078"
    assert loaded.servers[0].name == "lms"


def test_config_init_refuses_existing_without_force_and_force_overwrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    path.write_text("leave me alone\n", encoding="utf-8")

    first = main(["config", "init", "--path", str(path)])
    assert first == 1
    assert "already exists" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "leave me alone\n"

    second = main(["config", "init", "--path", str(path), "--force"])
    assert second == 0
    assert path.read_text(encoding="utf-8") == STARTER_CONFIG
    assert path.stat().st_mode & 0o777 == 0o600


def test_config_init_stdout_does_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.toml"
    code = main(["config", "init", "--path", str(path), "--stdout"])

    output = capsys.readouterr().out
    assert code == 0
    assert not path.exists()
    assert output == STARTER_CONFIG
    assert "[ingress]" in output


def test_config_init_works_without_loading_existing_config(tmp_path: Path) -> None:
    target = tmp_path / "new.toml"
    code = main(
        ["--config", str(tmp_path / "missing.toml"), "config", "init", "--path", str(target)]
    )
    assert code == 0
    assert target.exists()
