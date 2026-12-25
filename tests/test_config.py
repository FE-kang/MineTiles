from __future__ import annotations

from pathlib import Path

import pytest

from minetiles.config import DEFAULT_CONFIG_TEXT, load_settings, write_default_config
from minetiles.errors import ConfigError


def test_default_config_initializes_and_resolves_relative_paths(tmp_path):
    config = tmp_path / "config" / "minetiles.toml"
    write_default_config(config)
    assert config.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEXT
    settings = load_settings(config)

    assert settings.imagery_dir == (config.parent / "data" / "imagery").resolve()
    assert settings.work_dir == (config.parent / "data" / "work").resolve()
    assert settings.runs_dir == (config.parent / "data" / "runs").resolve()
    assert settings.published_dir == (config.parent / "data" / "published").resolve()
    assert settings.odm.mode == "docker"
    assert settings.odm.project_name == "mine"
    assert settings.odm.extra_args == ("--feature-quality", "high", "--skip-orthophoto")
    assert settings.odm.timeout_seconds == 0
    assert settings.lock_timeout_seconds == 0

    with pytest.raises(ConfigError, match="already exists"):
        write_default_config(config)


def test_example_config_is_valid_and_loads():
    path = Path(__file__).resolve().parents[1] / "minetiles.example.toml"
    settings = load_settings(path)
    assert settings.odm.mode == "docker"
    assert settings.odm.docker_image == "opendronemap/odm:latest"
    assert settings.odm.extra_args == ("--feature-quality", "high", "--skip-orthophoto")


def test_missing_and_invalid_config_errors(tmp_path):
    with pytest.raises(ConfigError, match="Config file not found"):
        load_settings(tmp_path / "missing.toml")

    config = tmp_path / "bad.toml"
    config.write_text("not = [valid", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_settings(config)

    config.write_text('[odm]\nmode = "cloud"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="mode"):
        load_settings(config)

    config.write_text('[odm]\nproject_name = "../escape"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="project_name"):
        load_settings(config)

    config.write_text('[odm]\ntimeout_seconds = -1\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="negative"):
        load_settings(config)

    config.write_text('[odm]\nextra_args = "--fast"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="array of strings"):
        load_settings(config)

    config.write_text('[lock]\ntimeout_seconds = "soon"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="numbers"):
        load_settings(config)
