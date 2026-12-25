from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from minetiles.config import load_settings


def make_glb() -> bytes:
    json_chunk = b'{"asset":{"version":"2.0"}}'
    padding = (-len(json_chunk)) % 4
    json_chunk += b" " * padding
    total = 12 + 8 + len(json_chunk)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<I4s", len(json_chunk), b"JSON")
        + json_chunk
    )


def make_b3dm() -> bytes:
    glb = make_glb()
    total = 28 + len(glb)
    return struct.pack("<4s6I", b"b3dm", 1, total, 0, 0, 0, 0) + glb


def tile_document(
    uri: str = "model.b3dm",
    *,
    children: list[dict] | None = None,
    version: str = "1.0",
    geometric_error: float = 0.0,
) -> dict:
    root = {
        "boundingVolume": {"box": [0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]},
        "geometricError": geometric_error,
        "content": {"uri": uri},
    }
    if children:
        root["children"] = children
    return {"asset": {"version": version}, "geometricError": geometric_error, "root": root}


def write_tileset(
    root: Path,
    *,
    uri: str = "model.b3dm",
    version: str = "1.0",
    children: list[dict] | None = None,
    b3dm_bytes: bytes | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "tileset.json").write_text(
        json.dumps(tile_document(uri, children=children, version=version), indent=2),
        encoding="utf-8",
    )
    (root / "model.b3dm").write_bytes(b3dm_bytes if b3dm_bytes is not None else make_b3dm())
    return root / "tileset.json"


def write_config(
    base: Path,
    *,
    mode: str = "docker",
    extra_args: tuple[str, ...] = (),
    docker_user: str = "",
    project_name: str = "mine",
) -> Path:
    extra = ", ".join(json.dumps(item) for item in extra_args)
    text = f'''[paths]
imagery = "imagery"
work = "work"
runs = "runs"
published = "published"

[odm]
mode = {json.dumps(mode)}
docker_executable = "docker"
docker_image = "opendronemap/odm:latest"
local_executable = "odm"
project_name = {json.dumps(project_name)}
docker_user = {json.dumps(docker_user)}
timeout_seconds = 0
extra_args = [{extra}]

[lock]
timeout_seconds = 0
'''
    path = base / "minetiles.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def settings(tmp_path: Path):
    config = write_config(tmp_path / "project")
    return load_settings(config)
