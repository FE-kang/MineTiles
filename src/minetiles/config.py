"""TOML configuration loading for MineTiles."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

DEFAULT_CONFIG_TEXT = '''# MineTiles configuration. Relative paths are resolved from this file's directory.
[paths]
imagery = "data/imagery"
work = "data/work"
runs = "data/runs"
published = "data/published"

[odm]
# docker: run the official ODM container. local: run an ODM-compatible local launcher.
mode = "docker"
docker_executable = "docker"
docker_image = "opendronemap/odm:latest"
local_executable = "odm"
project_name = "mine"
# Optional Docker --user value (for example "1000:1000"). Empty means image default.
docker_user = ""
timeout_seconds = 0
extra_args = ["--feature-quality", "high", "--skip-orthophoto"]

[lock]
timeout_seconds = 0
'''


@dataclass(frozen=True)
class OdmConfig:
    mode: str = "docker"
    docker_executable: str = "docker"
    docker_image: str = "opendronemap/odm:latest"
    local_executable: str = "odm"
    project_name: str = "mine"
    docker_user: str = ""
    timeout_seconds: float = 0
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    config_path: Path
    imagery_dir: Path
    work_dir: Path
    runs_dir: Path
    published_dir: Path
    odm: OdmConfig = field(default_factory=OdmConfig)
    lock_timeout_seconds: float = 0


def _resolve(base: Path, value: str) -> Path:
    return (base / Path(value).expanduser()).resolve()


def _as_string_list(value, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{field_name} must be an array of strings")
    return tuple(value)


def load_settings(path: str | Path) -> Settings:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(f"Config file not found: {config_path}. Run 'minetiles init' first.")
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    base = config_path.parent
    paths = data.get("paths", {})
    if not isinstance(paths, dict):
        raise ConfigError("[paths] must be a table")

    odm_raw = data.get("odm", {})
    lock_raw = data.get("lock", {})
    if not isinstance(odm_raw, dict) or not isinstance(lock_raw, dict):
        raise ConfigError("[odm] and [lock] must be tables")

    mode = odm_raw.get("mode", "docker")
    if mode not in {"docker", "local"}:
        raise ConfigError("odm.mode must be 'docker' or 'local'")

    project_name = odm_raw.get("project_name", "mine")
    if not isinstance(project_name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", project_name):
        raise ConfigError("odm.project_name must be a simple directory name")

    try:
        timeout = float(odm_raw.get("timeout_seconds", 0))
        lock_timeout = float(lock_raw.get("timeout_seconds", 0))
    except (TypeError, ValueError) as exc:
        raise ConfigError("timeout values must be numbers") from exc
    if timeout < 0 or lock_timeout < 0:
        raise ConfigError("timeout values cannot be negative")

    odm = OdmConfig(
        mode=mode,
        docker_executable=str(odm_raw.get("docker_executable", "docker")),
        docker_image=str(odm_raw.get("docker_image", "opendronemap/odm:latest")),
        local_executable=str(odm_raw.get("local_executable", "odm")),
        project_name=project_name,
        docker_user=str(odm_raw.get("docker_user", "")),
        timeout_seconds=timeout,
        extra_args=_as_string_list(odm_raw.get("extra_args"), "odm.extra_args"),
    )

    return Settings(
        config_path=config_path,
        imagery_dir=_resolve(base, str(paths.get("imagery", "data/imagery"))),
        work_dir=_resolve(base, str(paths.get("work", "data/work"))),
        runs_dir=_resolve(base, str(paths.get("runs", "data/runs"))),
        published_dir=_resolve(base, str(paths.get("published", "data/published"))),
        odm=odm,
        lock_timeout_seconds=lock_timeout,
    )


def write_default_config(path: Path) -> None:
    if path.exists():
        raise ConfigError(f"Config file already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG_TEXT, encoding="utf-8")
